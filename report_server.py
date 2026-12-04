"""内置 HTTP 服务 — 对外提供 /reports 静态页面（PRD §4.3 方案 B）。

只读、无上传、路径穿越由 SimpleHTTPRequestHandler 的 translate_path 兜底。

页面分三层：首页（分类卡片 + 最近报告 + 折叠的候补池）→
/?cat=<分类>（该类全部报告，按月分组，带前端搜索）→ 报告原文。
"""

from __future__ import annotations

import html
import logging
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from categories import CATEGORY_LABELS

LOGGER = logging.getLogger(__name__)

DEFAULT_TZ = "Asia/Dubai"  # 与 config.Settings.timezone 默认值一致
_WEEKDAYS = "一二三四五六日"

# 分类视觉元数据：图标、副标题与主题色（仅影响展示，不改分类键名）
_CATEGORY_META: dict[str, dict[str, str]] = {
    "llm_infra": {
        "sub": "LLM / MoE / 推理加速",
        "accent": "#60A5FA",
        "tint": "rgba(59, 130, 246, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>',
    },
    "coding_tools": {
        "sub": "IDE / Copilot / 编码辅助",
        "accent": "#34D399",
        "tint": "rgba(16, 185, 129, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>',
    },
    "agents": {
        "sub": "Workflow / Multi-Agent",
        "accent": "#818CF8",
        "tint": "rgba(129, 140, 248, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="10" rx="2"/><circle cx="12" cy="5" r="2"/><path d="M12 7v4"/><line x1="8" y1="16" x2="8" y2="16"/><line x1="16" y1="16" x2="16" y2="16"/></svg>',
    },
    "knowledge_docs": {
        "sub": "RAG / 向量检索 / 阅读",
        "accent": "#38BDF8",
        "tint": "rgba(56, 189, 248, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>',
    },
    "selfhost_nas": {
        "sub": "HomeLab / 私有化部署",
        "accent": "#2DD4BF",
        "tint": "rgba(45, 212, 191, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="8" rx="2" ry="2"/><rect x="2" y="14" width="20" height="8" rx="2" ry="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>',
    },
    "content_marketing": {
        "sub": "AIGC / 创作 / 增长工具",
        "accent": "#FB7185",
        "tint": "rgba(251, 113, 133, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m3 11 18-5v12L3 14v-3z"/><path d="M11.6 16.8a3 3 0 1 1-5.8-1.6"/></svg>',
    },
    "learning": {
        "sub": "教程 / Awesome / 导读",
        "accent": "#FBBF24",
        "tint": "rgba(251, 191, 36, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 10v6M2 10l10-5 10 5-10 5z"/><path d="M6 12v5c3 3 9 3 12 0v-5"/></svg>',
    },
    "other": {
        "sub": "前沿实验 / 底层工具",
        "accent": "#94A3B8",
        "tint": "rgba(148, 163, 184, 0.14)",
        "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
    },
}

INDEX_CSS = """
:root{
  --bg:#090C10;
  --surface:#10141B;
  --surface-2:#151B24;
  --border:rgba(255,255,255,0.08);
  --border-strong:rgba(255,255,255,0.16);
  --text:#F8FAFC;
  --text-2:#CBD5E1;
  --text-3:#94A3B8;
  --muted:#64748B;
  --blue:#3B82F6;
  --blue-hi:#60A5FA;
  --emerald:#34D399;
  --amber:#FBBF24;
  --red:#F87171;
  --sans:-apple-system,BlinkMacSystemFont,'Inter','Segoe UI','PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;
  --mono:'JetBrains Mono','SF Mono','Fira Code',Consolas,monospace;
}
*,*::before,*::after{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  background:var(--bg);
  background-image:
    radial-gradient(ellipse 80% 420px at 50% -60px,rgba(59,130,246,0.16),rgba(52,211,153,0.06) 48%,transparent 78%);
  background-repeat:no-repeat;
  color:var(--text);
  font-family:var(--sans);
  margin:0;
  padding:0;
  line-height:1.6;
  min-height:100vh;
  -webkit-font-smoothing:antialiased;
}
.topbar{
  position:sticky;top:0;z-index:40;
  background:rgba(9,12,16,0.82);
  backdrop-filter:blur(14px);
  -webkit-backdrop-filter:blur(14px);
  border-bottom:1px solid rgba(255,255,255,0.07);
}
.topbar-in{
  max-width:1200px;margin:0 auto;padding:12px 24px;
  display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;
}
.brand{
  display:inline-flex;align-items:center;gap:10px;
  color:var(--text);text-decoration:none;font-weight:600;font-size:14px;letter-spacing:-0.01em;
}
.brand-mark{
  width:26px;height:26px;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;
  background:linear-gradient(135deg,rgba(59,130,246,0.24),rgba(52,211,153,0.18));
  border:1px solid rgba(96,165,250,0.35);color:var(--blue-hi);
}
.brand-mark svg{width:15px;height:15px}
.radar-pill{
  display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:999px;
  background:rgba(16,185,129,0.12);border:1px solid rgba(52,211,153,0.24);
  color:var(--emerald);font-family:var(--mono);font-size:11px;font-weight:500;
}
.radar-dot{width:6px;height:6px;border-radius:50%;background:var(--emerald);box-shadow:0 0 8px var(--emerald)}
.nav-search{
  flex:1 1 280px;max-width:440px;position:relative;display:flex;align-items:center;
}
.nav-search svg{
  position:absolute;left:12px;width:15px;height:15px;color:var(--muted);pointer-events:none;
}
.nav-search input{
  width:100%;background:rgba(16,20,27,0.9);border:1px solid var(--border);border-radius:10px;
  color:var(--text);padding:8px 54px 8px 36px;font-size:13px;outline:none;transition:border-color .15s,box-shadow .15s;
}
.nav-search input:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(59,130,246,0.14)}
.kbd{
  position:absolute;right:10px;padding:1px 6px;border-radius:5px;font-family:var(--mono);font-size:11px;
  color:var(--muted);background:rgba(255,255,255,0.04);border:1px solid var(--border);pointer-events:none;
}
.nav-links{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.nav-pill{
  display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:9px;
  font-size:12.5px;font-weight:500;color:var(--text-3);text-decoration:none;
  border:1px solid transparent;transition:all .15s;
}
.nav-pill:hover{color:var(--text);background:rgba(255,255,255,0.04);border-color:var(--border)}
.nav-pill.active{
  color:var(--text);background:rgba(59,130,246,0.14);border-color:rgba(96,165,250,0.32);
}
.wrap{max-width:1200px;margin:0 auto;padding:28px 24px 64px}
.hero-panel{
  position:relative;overflow:hidden;
  background:linear-gradient(135deg,rgba(22,28,39,0.92) 0%,rgba(16,20,27,0.96) 55%,rgba(14,26,28,0.92) 100%);
  border:1px solid var(--border);border-radius:16px;padding:26px 28px;margin-bottom:30px;
  display:flex;align-items:center;justify-content:space-between;gap:24px;flex-wrap:wrap;
  box-shadow:0 16px 40px -24px rgba(0,0,0,0.8);
}
.hero-panel::before{
  content:"";position:absolute;inset:0 0 auto 0;height:2px;
  background:linear-gradient(90deg,rgba(59,130,246,0.75),rgba(52,211,153,0.65),transparent 85%);
}
.hero-eyebrow{
  display:inline-flex;align-items:center;gap:8px;font-family:var(--mono);font-size:11px;
  letter-spacing:0.06em;text-transform:uppercase;color:var(--emerald);margin-bottom:8px;
}
h1{font-size:30px;font-weight:700;letter-spacing:-0.025em;margin:0 0 8px;line-height:1.2}
h1 a{color:inherit;text-decoration:none}
h1 a:hover{color:var(--blue-hi)}
.grad-text{
  background:linear-gradient(120deg,#60A5FA 0%,#34D399 100%);
  -webkit-background-clip:text;background-clip:text;color:transparent;
}
p.sub{color:var(--text-3);font-size:14px;margin:0;max-width:640px}
.kpi-strip{display:flex;align-items:stretch;gap:10px;flex-wrap:wrap}
.kpi-card{
  min-width:118px;padding:12px 16px;border-radius:12px;text-decoration:none;
  background:rgba(9,12,16,0.55);border:1px solid var(--border);
  display:flex;flex-direction:column;gap:2px;transition:border-color .15s,transform .15s;
}
a.kpi-card:hover{border-color:rgba(96,165,250,0.4);transform:translateY(-1px)}
.kpi-val{
  font-family:var(--mono);font-size:20px;font-weight:700;line-height:1.2;
  font-variant-numeric:tabular-nums;color:var(--text);
}
.kpi-val.kpi-green{color:var(--emerald)}
.kpi-val.kpi-amber{color:var(--amber)}
.kpi-lbl{font-size:11.5px;color:var(--text-3)}
.sec-head{
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  margin:28px 0 14px;
}
h2{
  font-size:16px;font-weight:600;margin:0;color:var(--text);
  display:flex;align-items:center;gap:8px;flex-wrap:wrap;letter-spacing:-0.01em;
}
h2 .n{
  font-family:var(--mono);font-size:11.5px;color:var(--text-3);
  background:rgba(255,255,255,0.05);border:1px solid var(--border);
  padding:1px 8px;border-radius:999px;font-variant-numeric:tabular-nums;
}
h2 .hint{font-size:12px;font-weight:400;color:var(--muted)}
.filter-chips{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.chip-btn{
  cursor:pointer;background:var(--surface);border:1px solid var(--border);color:var(--text-3);
  border-radius:999px;padding:5px 12px;font-size:12px;font-family:var(--sans);transition:all .15s;
}
.chip-btn:hover{color:var(--text);border-color:var(--border-strong)}
.chip-btn.active{
  color:#DBEAFE;background:rgba(59,130,246,0.16);border-color:rgba(96,165,250,0.45);
}
.cats{
  display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:0 0 8px;
}
a.cat{
  background:var(--surface);border:1px solid var(--border);border-radius:12px;
  padding:16px 18px;text-decoration:none;display:flex;flex-direction:column;gap:10px;
  transition:border-color .15s,background .15s,transform .15s;
}
a.cat:hover{border-color:rgba(96,165,250,0.45);background:var(--surface-2);transform:translateY(-1px)}
.cat-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.cat-ico{
  width:32px;height:32px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;
  flex:0 0 auto;border:1px solid rgba(255,255,255,0.08);
}
.cat-ico svg{width:16px;height:16px}
a.cat .l{color:var(--text);font-size:14.5px;font-weight:600;line-height:1.3}
.cat-sub{font-size:11.5px;color:var(--muted);margin-top:2px}
a.cat .n{
  color:var(--text-2);font-family:var(--mono);font-size:11.5px;font-weight:600;
  background:rgba(255,255,255,0.05);border:1px solid var(--border);
  padding:2px 8px;border-radius:999px;font-variant-numeric:tabular-nums;white-space:nowrap;
}
.cat-foot{display:flex;align-items:center;gap:8px;margin-top:auto}
.cat-bar{flex:1 1 auto;height:4px;border-radius:999px;background:rgba(255,255,255,0.06);overflow:hidden}
.cat-fill{display:block;height:100%;border-radius:999px}
.cat-pct{font-family:var(--mono);font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
ul{list-style:none;padding:0;margin:0}
ul.cards-grid{
  display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;
}
li.rcard{
  background:var(--surface);border:1px solid var(--border);border-radius:12px;
  padding:16px 18px;display:flex;flex-direction:column;gap:10px;position:relative;
  transition:border-color .15s,background .15s,transform .15s;min-width:0;
}
li.rcard:hover{border-color:var(--border-strong);background:var(--surface-2);transform:translateY(-1px)}
li.rcard.rcard-high{
  border-color:rgba(52,211,153,0.24);
  background:linear-gradient(180deg,rgba(16,185,129,0.05) 0%,var(--surface) 45%);
}
li.rcard.rcard-high:hover{border-color:rgba(52,211,153,0.45)}
li.rcard .top{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
li.rcard .nm-box{min-width:0;flex:1 1 auto}
li.rcard .nm{
  font-family:var(--mono);font-size:13.5px;font-weight:600;color:var(--text);
  line-height:1.4;word-break:break-word;overflow-wrap:anywhere;display:block;
}
li.rcard .nm a{color:var(--blue-hi);text-decoration:none}
li.rcard .nm a:hover{color:#93C5FD;text-decoration:underline}
li.rcard .nm a::after{content:" ↗";font-size:11px;opacity:0.7}
li.rcard .nm a.ext{color:inherit}
li.rcard .nm a.ext:hover{color:var(--blue-hi)}
li.rcard .nm a.ext::after{content:" GitHub ↗";font-size:11px;opacity:0.55}
.sc-box{
  flex:0 0 auto;display:flex;flex-direction:column;align-items:flex-end;
  padding:4px 9px;border-radius:8px;border:1px solid transparent;text-align:right;
}
.sc-box.s-high{background:rgba(16,185,129,0.12);border-color:rgba(52,211,153,0.28);color:var(--emerald)}
.sc-box.s-mid{background:rgba(245,158,11,0.12);border-color:rgba(251,191,36,0.26);color:var(--amber)}
.sc-box.s-low{background:rgba(239,68,68,0.12);border-color:rgba(248,113,113,0.26);color:var(--red)}
.sc-box .sc{
  font-family:var(--mono);font-size:15.5px;font-weight:700;line-height:1.1;
  font-variant-numeric:tabular-nums;
}
.sc-box .sc-sub{font-size:10px;opacity:0.85;line-height:1.2;margin-top:2px;white-space:nowrap}
.badges-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.b{
  display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;
  font-size:11px;font-weight:500;line-height:1.4;white-space:nowrap;
}
.b-ok{background:rgba(34,197,94,0.14);color:#4ADE80;border:1px solid rgba(74,222,128,0.22)}
.b-warn{background:rgba(245,158,11,0.14);color:#FBBF24;border:1px solid rgba(251,191,36,0.22)}
.b-err{background:rgba(239,68,68,0.14);color:#F87171;border:1px solid rgba(248,113,113,0.22)}
.b-idle{background:#181B22;color:#94A3B8;border:1px solid var(--border)}
.b-blk{background:rgba(59,130,246,0.14);color:#60A5FA;border:1px solid rgba(96,165,250,0.24)}
.b-cat{
  background:rgba(255,255,255,0.04);color:var(--text-3);border:1px solid var(--border);
  text-decoration:none;
}
a.b-cat:hover{color:var(--text);border-color:var(--border-strong)}
li.rcard .ol{
  font-size:13px;color:var(--text-2);line-height:1.55;word-break:break-word;flex:1 1 auto;
}
li.rcard .meta{
  display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;
  padding-top:10px;border-top:1px solid rgba(255,255,255,0.06);
  color:var(--muted);font-size:11.5px;font-family:var(--mono);font-variant-numeric:tabular-nums;
}
.meta-left,.meta-right{display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap}
.mono{font-family:var(--mono)}
.empty{
  color:var(--muted);text-align:center;padding:64px 20px;font-size:14px;line-height:1.8;
  background:var(--surface);border:1px dashed var(--border);border-radius:14px;
}
details.blk{
  margin-top:32px;background:var(--surface);border:1px solid var(--border);
  border-radius:14px;padding:16px 20px;
}
details.blk summary{
  cursor:pointer;color:var(--text-2);font-size:15px;font-weight:600;padding:4px 0;
  user-select:none;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  list-style:none;
}
details.blk summary::-webkit-details-marker{display:none}
details.blk summary:hover{color:var(--text)}
details.blk summary .sum-left{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
details.blk summary .hint{font-size:12px;font-weight:400;color:var(--muted)}
details.blk summary .chev{
  font-size:12px;color:var(--text-3);font-family:var(--mono);
  background:rgba(255,255,255,0.04);border:1px solid var(--border);padding:3px 10px;border-radius:999px;
}
details.blk summary .chev-open{display:none}
details.blk[open] summary .chev-closed{display:none}
details.blk[open] summary .chev-open{display:inline}
details.blk[open] summary{margin-bottom:16px;padding-bottom:12px;border-bottom:1px solid var(--border)}
.filter-empty{display:none;margin-top:12px}
.back{
  display:inline-flex;align-items:center;gap:6px;color:var(--text-3);font-size:13px;
  text-decoration:none;margin-bottom:14px;
}
.back:hover{color:var(--blue-hi)}
.cat-banner{
  background:linear-gradient(135deg,rgba(22,28,39,0.92),rgba(16,20,27,0.96));
  border:1px solid var(--border);border-radius:16px;padding:22px 26px;margin-bottom:18px;
}
.cat-banner-top{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:8px}
.cat-banner h1{margin:0;font-size:26px}
.cat-switcher{
  display:flex;align-items:center;gap:8px;overflow-x:auto;padding:2px 0 14px;margin-bottom:8px;
}
.cat-tab{
  flex:0 0 auto;display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:999px;
  background:var(--surface);border:1px solid var(--border);color:var(--text-3);
  text-decoration:none;font-size:12.5px;transition:all .15s;
}
.cat-tab:hover{color:var(--text);border-color:var(--border-strong)}
.cat-tab.active{
  color:#EFF6FF;background:rgba(59,130,246,0.16);border-color:rgba(96,165,250,0.48);font-weight:600;
}
.cat-tab .n{font-family:var(--mono);font-size:11px;opacity:0.8}
.toolbar{
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  margin-bottom:22px;
}
.q-wrap{flex:1 1 320px;position:relative}
.q{
  width:100%;background:var(--surface);border:1px solid var(--border);
  border-radius:10px;color:var(--text);padding:10px 64px 10px 14px;font-size:14px;outline:none;
}
.q:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(59,130,246,0.14)}
.q-clear{
  position:absolute;right:8px;top:50%;transform:translateY(-50%);
  background:rgba(255,255,255,0.05);border:1px solid var(--border);color:var(--text-3);
  border-radius:6px;padding:2px 8px;font-size:11px;font-family:var(--mono);cursor:pointer;
}
.q-clear:hover{color:var(--text);border-color:var(--border-strong)}
.month{margin-bottom:28px}
.month-head{
  display:flex;align-items:center;gap:12px;margin:20px 0 14px;
}
h3.m{
  font-size:13.5px;font-weight:600;margin:0;color:var(--text-2);font-family:var(--mono);
  white-space:nowrap;
}
.month-line{flex:1 1 auto;height:1px;background:var(--border)}
.month-cnt{
  font-family:var(--mono);font-size:11px;color:var(--muted);
  background:rgba(255,255,255,0.04);border:1px solid var(--border);
  padding:1px 8px;border-radius:999px;
}
.site-foot{
  margin-top:44px;padding-top:18px;border-top:1px solid rgba(255,255,255,0.06);
  display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  font-size:11.5px;color:var(--muted);font-family:var(--mono);
}
@media(max-width:1040px){
  .cats{grid-template-columns:repeat(2,minmax(0,1fr))}
  ul.cards-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media(max-width:680px){
  .wrap{padding:20px 16px 48px}
  .topbar-in{padding:10px 16px}
  .hero-panel{padding:20px 18px}
  h1{font-size:24px}
  .cats{grid-template-columns:1fr}
  ul.cards-grid{grid-template-columns:1fr}
  .nav-search{order:3;max-width:none;flex:1 1 100%}
}
"""

# 前端交互：分类页 flt() 搜索 + 评分分段筛选 + 首页检索与过滤 + ⌘K 快捷键
_FILTER_JS = """
var _q='', _tier='all';
function _applyFilter(){
  var q=_q.trim().toLowerCase();
  var months=document.querySelectorAll('.month');
  var fe=document.getElementById('filter-empty');
  if(months.length){
    var totalShown=0;
    months.forEach(function(m){
      var n=0;
      m.querySelectorAll('li.rcard').forEach(function(li){
        var hitTxt=!q||li.textContent.toLowerCase().indexOf(q)>-1;
        var sc=parseFloat(li.getAttribute('data-score')||'0');
        var st=li.getAttribute('data-status')||'';
        var hitTier=(_tier==='all')||(_tier==='high'&&sc>=80)||(_tier==='mid'&&sc<80)||(_tier==='pushed'&&st==='pushed');
        var show=hitTxt&&hitTier;
        li.style.display=show?'':'none';
        if(show)n++;
      });
      m.style.display=n?'':'none';
      totalShown+=n;
    });
    if(fe)fe.style.display=totalShown?'none':'block';
    return;
  }
  var cards=document.querySelectorAll('#recent-grid li.rcard');
  var recentShown=0;
  cards.forEach(function(li){
    var hitTxt=!q||li.textContent.toLowerCase().indexOf(q)>-1;
    var sc=parseFloat(li.getAttribute('data-score')||'0');
    var st=li.getAttribute('data-status')||'';
    var hitTier=(_tier==='all')||(_tier==='high'&&sc>=80)||(_tier==='mid'&&sc<80)||(_tier==='pushed'&&st==='pushed');
    var show=hitTxt&&hitTier;
    li.style.display=show?'':'none';
    if(show)recentShown++;
  });
  if(fe)fe.style.display=recentShown?'none':'block';
  var blk=document.getElementById('backlog');
  if(blk){
    var bCards=blk.querySelectorAll('li.rcard');
    var bHits=0;
    bCards.forEach(function(li){
      var hitTxt=!q||li.textContent.toLowerCase().indexOf(q)>-1;
      li.style.display=hitTxt?'':'none';
      if(hitTxt)bHits++;
    });
    if(q&&bHits>0){blk.open=true;}
  }
}
function flt(v){_q=v||'';_applyFilter();}
function setTier(t,btn){
  _tier=t||'all';
  document.querySelectorAll('.chip-btn').forEach(function(b){b.classList.remove('active');});
  if(btn)btn.classList.add('active');
  _applyFilter();
}
function clearQ(sel){
  var el=document.querySelector(sel);
  if(el){el.value='';flt('');el.focus();}
}
function openBacklog(){
  var blk=document.getElementById('backlog');
  if(blk){blk.open=true;blk.scrollIntoView({behavior:'smooth'});}
}
document.addEventListener('keydown',function(e){
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){
    var el=document.querySelector('.q')||document.getElementById('home-q');
    if(el){e.preventDefault();el.focus();el.select();}
  }else if(e.key==='Escape'){
    var active=document.activeElement;
    if(active&&(active.classList.contains('q')||active.id==='home-q')){
      active.value='';flt('');
    }
  }
});
"""

# 首页「运行概况」块的样式
OVERVIEW_CSS = """
.overview{
  background:var(--surface);border:1px solid var(--border);border-radius:14px;
  padding:18px 22px;margin:0 0 8px;
}
.ov-stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}
.ov-stat{
  padding:10px 14px;border-radius:10px;background:rgba(9,12,16,0.55);border:1px solid var(--border);
  display:flex;flex-direction:column;gap:2px;
}
.ov-sub{font-size:12.5px;font-weight:600;color:var(--text-3);margin:18px 0 8px;letter-spacing:.02em}
ul.days{display:flex;flex-direction:column;gap:0}
li.day{
  display:grid;grid-template-columns:150px 92px 1fr;align-items:baseline;gap:12px;
  padding:10px 0;border-top:1px solid rgba(255,255,255,0.06);
}
li.day:first-child{border-top:none}
.day-when{display:flex;flex-direction:column;line-height:1.35}
.day-no{font-size:11px;color:var(--muted)}
.day-date{font-size:13px;color:var(--text-2)}
li.day .b{justify-self:start}
.day-detail{font-size:13px;color:var(--text-2);line-height:1.6;overflow-wrap:anywhere}
.day-detail a{color:var(--blue-hi);text-decoration:none;font-family:var(--mono)}
.day-detail a:hover{text-decoration:underline}
.day-detail .mono{font-size:11.5px;color:var(--emerald)}
.ov-note{font-size:11.5px;color:var(--muted);margin:10px 0 0}
@media(max-width:1040px){.ov-stats{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:680px){
  .ov-stats{grid-template-columns:repeat(2,minmax(0,1fr))}
  li.day{grid-template-columns:1fr auto;gap:6px 10px}
  .day-detail{grid-column:1 / -1}
}
"""

_BRAND_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3"/>'
    '<path d="M12 3v3M12 18v3M3 12h3M18 12h3"/></svg>'
)
_SEARCH_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>'
)


class ReportRequestHandler(SimpleHTTPRequestHandler):
    """把 data_dir 作为根目录；/ 渲染报告索引；/health 供 Docker 健康检查。"""

    def __init__(self, *args, directory: str, **kwargs) -> None:
        super().__init__(*args, directory=directory, **kwargs)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        LOGGER.debug("HTTP %s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        if path == "/health":
            self._send_text(200, "ok")
            return
        if path in ("/", "/reports"):
            cat = (parse_qs(parts.query).get("cat") or [""])[0]
            if cat:
                self._send_html(200, self._render_category(cat))
            else:
                self._send_html(200, self._render_index())
            return
        super().do_GET()

    # ------------------------------------------------------------------ 工具

    def _send_text(self, code: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, code: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _topbar(
        self,
        *,
        active: str = "home",
        backlog_count: int = 0,
        show_search: bool = False,
        crumb: str = "",
    ) -> str:
        search_html = ""
        if show_search:
            search_html = (
                '<div class="nav-search">'
                f"{_SEARCH_SVG}"
                '<input id="home-q" type="search" placeholder="搜索项目、摘要或模型..." '
                'oninput="flt(this.value)">'
                '<span class="kbd">⌘K</span></div>'
            )
        home_cls = "nav-pill active" if active == "home" else "nav-pill"
        links = f'<a class="{home_cls}" href="/">总览</a>'
        if backlog_count > 0 and active == "home":
            links += (
                f'<a class="nav-pill" href="#backlog" onclick="openBacklog();return false;">'
                f'候补池 <span class="mono">{backlog_count}</span></a>'
            )
        return (
            '<header class="topbar"><div class="topbar-in">'
            '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">'
            f'<a class="brand" href="/"><span class="brand-mark">{_BRAND_SVG}</span>'
            '<span>GitHub AI Insight</span></a>'
            '<span class="radar-pill"><span class="radar-dot"></span>AI Radar</span>'
            + (f'<span style="color:var(--muted);font-size:12px">/ {html.escape(crumb)}</span>' if crumb else "")
            + "</div>"
            f"{search_html}"
            f'<nav class="nav-links">{links}</nav>'
            "</div></header>"
        )

    def _page(self, title: str, body: str, *, head: str = "", topbar: str = "") -> str:
        nav = topbar or self._topbar()
        return (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='color-scheme' content='dark'>"
            f"<title>{title}</title>"
            f"<style>{INDEX_CSS}{OVERVIEW_CSS}</style>{head}</head><body>"
            f"{nav}"
            f"<main class='wrap'>{body}"
            "<footer class='site-foot'>"
            "<span>● GitHub AI Insight · Self-Hosted AI Radar</span>"
            "<span>3-COL BENTO · OFFLINE-READY</span>"
            "</footer></main></body></html>"
        )

    # ------------------------------------------------------------------ 数据

    def _read_records(self) -> list[dict]:
        """从 SQLite 读全部记录。数据库是二进制文件，NAS 上没终端就看不了，
        这个页面是唯一的可视入口，所以读失败也只能降级成空列表而不是报错。"""
        db_path = Path(self.directory) / "github_ai_insight.db"
        if not db_path.exists():
            return []
        try:
            # 只读打开，绝不干扰正在写库的调度进程
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT * FROM projects "
                    "ORDER BY COALESCE(pushed_at, fetched_at) DESC, total_score DESC"
                ).fetchall()
            finally:
                conn.close()
            return [dict(r) for r in rows]
        except sqlite3.Error as exc:
            LOGGER.warning("读取数据库失败: %s", exc)
            return []

    @staticmethod
    def _cat_key(r: dict) -> str:
        """记录的业务分类键。空值与失效键（改过分类定义）都归入 other，
        保证首页卡片计数与分类页内容一致。"""
        key = str(r.get("category") or "")
        return key if key in CATEGORY_LABELS else "other"

    @staticmethod
    def _score_class(score: float) -> str:
        return "s-high" if score >= 80 else ("s-mid" if score >= 50 else "s-low")

    @staticmethod
    def _score_label(score: float) -> str:
        return "高分精选" if score >= 80 else ("观察跟踪" if score >= 50 else "候补观察")

    @staticmethod
    def _fmt_stars(val: object) -> str:
        try:
            num = int(val or 0)
        except (TypeError, ValueError):
            return ""
        if num <= 0:
            return ""
        return f"{num / 1000:.1f}k" if num >= 1000 else str(num)

    def _row_html(
        self, r: dict, existing: set[str], *, show_cat: bool = True
    ) -> str:
        score = float(r.get("total_score") or 0)
        name = html.escape(str(r.get("repo_name") or ""))
        one = html.escape(str(r.get("one_liner") or r.get("description") or ""))
        status = str(r.get("status") or "")
        model = html.escape(str(r.get("llm_model") or "—"))
        stamp = str(r.get("pushed_at") or r.get("fetched_at") or "")[:10]
        cat_key = self._cat_key(r)
        cat_label = CATEGORY_LABELS[cat_key]

        badge = {
            "pushed": '<span class="b b-ok">已推送</span>',
            "degraded": '<span class="b b-warn">降级推送</span>',
            "failed": '<span class="b b-err">推送失败</span>',
            "skipped": '<span class="b b-idle">候补中</span>',
        }.get(status, f'<span class="b b-idle">{html.escape(status)}</span>')

        if r.get("from_backlog"):
            badge += ' <span class="b b-blk">往期精选</span>'
        if show_cat:
            badge += f' <a class="b b-cat" href="/?cat={cat_key}">{cat_label}</a>'

        fname = str(r.get("report_path") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if fname and fname in existing:
            title = f'<a href="/reports/{html.escape(fname)}">{name}</a>'
        else:
            # 没生成报告（候补池等），名字至少能点到项目主页
            url = str(r.get("repo_url") or "").strip()
            if not url.startswith(("https://", "http://")):
                url = f"https://github.com/{r.get('repo_name') or ''}" if name else ""
            title = (
                f'<a class="ext" href="{html.escape(url)}" target="_blank" '
                f'rel="noopener noreferrer" title="暂无报告，打开项目主页">{name}</a>'
                if url else name
            )

        sc_cls = self._score_class(score)
        card_cls = "rcard rcard-high" if score >= 80 else "rcard"

        right_meta: list[str] = []
        stars_txt = self._fmt_stars(r.get("stars"))
        if stars_txt:
            right_meta.append(f"★ {stars_txt}")
        lang = str(r.get("language") or "").strip()
        if lang:
            right_meta.append(html.escape(lang))
        right_html = (
            f'<span class="meta-right">{" · ".join(right_meta)}</span>'
            if right_meta else ""
        )

        return (
            f'<li class="{card_cls}" data-score="{score:.1f}" data-status="{html.escape(status)}">'
            f'<div class="top"><div class="nm-box"><span class="nm">{title}</span></div>'
            f'<div class="sc-box {sc_cls}"><span class="sc">{score:.1f}</span>'
            f'<span class="sc-sub">{self._score_label(score)}</span></div></div>'
            f'<div class="badges-row">{badge}</div>'
            f'<div class="ol">{one}</div>'
            f'<div class="meta"><span class="meta-left">{stamp} · {model}</span>'
            f'{right_html}</div></li>'
        )

    # ------------------------------------------------------------------ 运行概况

    def _read_runs(self) -> list[dict]:
        """runs 表是后加的：老库（只跑 --serve、还没跑过新版流水线）没有这张表，按空处理。"""
        db_path = Path(self.directory) / "github_ai_insight.db"
        if not db_path.exists():
            return []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT * FROM runs ORDER BY run_date, id").fetchall()
            finally:
                conn.close()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            return []

    def _local_date(self, stamp: object) -> date | None:
        """库里的时间戳是 UTC ISO 串，换成调度时区的本地日期再按天归组。"""
        text = str(stamp or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(self.server.tz).date()  # type: ignore[attr-defined]

    def _local_dt(self, stamp: object) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(stamp or "").strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(self.server.tz)  # type: ignore[attr-defined]

    @staticmethod
    def _fmt_day(d: date) -> str:
        return f"{d.month}月{d.day}日 周{_WEEKDAYS[d.weekday()]}"

    def _render_overview(self, records: list[dict], existing: set[str]) -> str:
        """首页顶部的运行概况：第几天、推送了多少、几天没推送、推送率、最近三天。

        第 1 天 = 库里最早一条记录（项目或运行记录）的日期。
        某天算「有推送」= 当天有项目被推送出去（按 pushed_at 的本地日期）。
        今天还没跑过时，今天不计入天数，免得早上打开页面推送率就被拉低。
        """
        runs = self._read_runs()
        now = self.server.now_fn()  # type: ignore[attr-defined]
        today = now.date()

        pushed_by_day: dict[date, list[dict]] = {}
        analyzed_by_day: dict[date, list[dict]] = {}
        first: date | None = None
        for r in records:
            for key in ("fetched_at", "pushed_at"):
                d = self._local_date(r.get(key))
                if d and (first is None or d < first):
                    first = d
            status = str(r.get("status") or "")
            if status in ("pushed", "degraded"):
                d = self._local_date(r.get("pushed_at") or r.get("fetched_at"))
                if d:
                    pushed_by_day.setdefault(d, []).append(r)
            elif status != "retry":
                d = self._local_date(r.get("fetched_at"))
                if d:
                    analyzed_by_day.setdefault(d, []).append(r)
        runs_by_day: dict[date, list[dict]] = {}
        for run in runs:
            try:
                d = date.fromisoformat(str(run.get("run_date") or "")[:10])
            except ValueError:
                continue
            runs_by_day.setdefault(d, []).append(run)
            if first is None or d < first:
                first = d
        if first is None:
            return ""

        # 今天的定时点（只有常驻调度模式才知道）。过点 5 分钟还没有任何运行记录 = 到点没跑，
        # 这一天计入「没推送」；还没到点或正在跑，今天先不计入。
        tz = self.server.tz  # type: ignore[attr-defined]
        sched = getattr(self.server, "schedule_time", None)
        sched_dt: datetime | None = None
        if sched:
            try:
                hh, mm = (int(x) for x in str(sched).split(":"))
                sched_dt = datetime.combine(today, datetime.min.time(), tzinfo=tz).replace(hour=hh, minute=mm)
            except ValueError:
                sched_dt = None
        today_runs = runs_by_day.get(today) or []
        missed_today = bool(sched_dt and now >= sched_dt + timedelta(minutes=5)
                            and not today_runs and today not in pushed_by_day)
        today_done = (today in pushed_by_day or missed_today
                      or any(r.get("finished_at") for r in today_runs))
        last_counted = today if today_done else today - timedelta(days=1)
        day_no = (today - first).days + 1
        counted = max((last_counted - first).days + 1, 0)
        push_days = sum(1 for d in pushed_by_day if first <= d <= last_counted)
        pushed_total = sum(len(v) for d, v in pushed_by_day.items() if d <= last_counted)
        no_push = counted - push_days
        rate = f"{push_days * 100 / counted:.0f}%" if counted else "—"
        tracking_since = min(runs_by_day) if runs_by_day else None

        def _day_line(d: date) -> tuple[str, str, str]:
            """返回 (状态标签 class, 标签文字, 详情 html)。"""
            pushed = pushed_by_day.get(d) or []
            if pushed:
                items = []
                for r in sorted(pushed, key=lambda x: -(float(x.get("total_score") or 0))):
                    name = html.escape(str(r.get("repo_name") or ""))
                    fname = str(r.get("report_path") or "").replace("\\", "/").rsplit("/", 1)[-1]
                    if fname and fname in existing:
                        href = f"/reports/{fname}"
                    else:
                        href = str(r.get("repo_url") or "") or f"https://github.com/{r.get('repo_name') or ''}"
                    one = html.escape(str(r.get("one_liner") or ""))
                    items.append(
                        f'<a href="{html.escape(href)}">{name}</a>'
                        f' <span class="mono">{float(r.get("total_score") or 0):.1f}</span>'
                        + (f" · {one}" if one else "")
                    )
                return "b-ok", f"推送 {len(pushed)} 个", "；".join(items)
            day_runs = runs_by_day.get(d) or []
            if day_runs:
                run = day_runs[-1]
                if not run.get("finished_at"):
                    started = self._local_dt(run.get("started_at"))
                    hhmm = started.strftime("%H:%M") if started else "某时"
                    if d == today and started and now - started < timedelta(hours=2):
                        return "b-blk", "正在运行", f"{hhmm} 开始，跑完后这里会更新"
                    return ("b-err", "运行中断",
                            f"{hhmm} 开始运行，但一直没有结束：多半是中途容器重启、NAS 重启或进程被杀。"
                            f"看容器日志里 {hhmm} 之后的内容")
                reason = str(run.get("reason") or "")
                if not run.get("ok"):
                    return "b-err", "运行失败", html.escape(reason or str(run.get("error") or "原因未知"))
                if reason == "完成" and run.get("error"):
                    return "b-err", "推送失败", html.escape(str(run.get("error")))
                analyzed = int(run.get("analyzed") or 0)
                if analyzed == 0:
                    return "b-idle", "没有推送", "去重后没有新项目，候补池也没有可推的"
                top = run.get("top_score")
                top_txt = f"，最高 {float(top):.1f} 分" if top is not None else ""
                why = f"（{html.escape(reason)}）" if reason and reason != "完成" else ""
                return "b-warn", "没有推送", f"分析了 {analyzed} 个新项目{top_txt}，没有达标的{why}"
            analyzed_rows = analyzed_by_day.get(d) or []
            if analyzed_rows:
                scores = [float(r.get("total_score") or 0) for r in analyzed_rows]
                top_txt = f"，最高 {max(scores):.1f} 分" if scores else ""
                return "b-warn", "没有推送", f"分析了 {len(analyzed_rows)} 个新项目{top_txt}，没有达标的"
            if d == today:
                if sched_dt is None:
                    return "b-idle", "今天还没跑", "定时任务跑完后这里会更新"
                if now < sched_dt:
                    return "b-idle", "还没到点", f"每天 {sched} 自动运行，现在 {now:%H:%M}"
                if now < sched_dt + timedelta(minutes=5):
                    return "b-blk", "即将运行", f"{sched} 的定时任务刚到点，稍后刷新"
                started = getattr(self.server, "started_at", None)
                if started and started > sched_dt:
                    return ("b-err", "错过了今天",
                            f"服务今天 {started:%H:%M} 才启动，晚于 {sched} 的定时点，今天的定时任务不会再触发。"
                            f"要补跑可以在容器里执行 <code>python main.py --now</code>，否则等明天 {sched}")
                since = f"{started:%m-%d %H:%M}" if started else "今天之前"
                return ("b-err", "到点没跑",
                        f"服务从 {since} 起一直在运行，但今天 {sched} 的定时任务没有留下运行记录。"
                        f"看容器日志里 {sched} 前后有没有「开始执行」或报错")
            if tracking_since and d >= tracking_since:
                return "b-err", "没有运行", "当天没有运行记录，服务可能没在跑"
            return "b-idle", "没有记录", "当天没有新项目，或服务没在跑"

        rows = []
        for offset in range(3):
            d = today - timedelta(days=offset)
            if d < first:
                break
            cls, label, detail = _day_line(d)
            rows.append(
                f'<li class="day"><div class="day-when"><span class="day-no mono">第 {(d - first).days + 1} 天</span>'
                f'<span class="day-date">{self._fmt_day(d)}</span></div>'
                f'<span class="b {cls}">{label}</span>'
                f'<div class="day-detail">{detail}</div></li>'
            )

        note = ""
        if tracking_since is None or tracking_since > first:
            since = f"{tracking_since.isoformat()} 之前" if tracking_since else "目前"
            note = (f'<p class="ov-note">{since}的「没有推送」是按项目记录推算的：'
                    "某天没有任何项目记录时，分不清是没有新项目还是服务没跑。</p>")

        return (
            '<section class="overview">'
            '<div class="sec-head" style="margin-top:0">'
            f'<h2>运行概况 <span class="n">第 {day_no} 天</span>'
            f'<span class="hint">从 {first.isoformat()} 第一条记录算起</span></h2></div>'
            '<div class="ov-stats">'
            f'<div class="ov-stat"><span class="kpi-val">{counted}</span><span class="kpi-lbl">已运行天数</span></div>'
            f'<div class="ov-stat"><span class="kpi-val kpi-green">{pushed_total}</span><span class="kpi-lbl">推送项目</span></div>'
            f'<div class="ov-stat"><span class="kpi-val">{push_days}</span><span class="kpi-lbl">有推送的天数</span></div>'
            f'<div class="ov-stat"><span class="kpi-val kpi-amber">{no_push}</span><span class="kpi-lbl">没推送的天数</span></div>'
            f'<div class="ov-stat"><span class="kpi-val kpi-green">{rate}</span><span class="kpi-lbl">推送率（按天）</span></div>'
            "</div>"
            '<h3 class="ov-sub">最近三天</h3>'
            f'<ul class="days">{"".join(rows)}</ul>{note}</section>'
        )

    # ------------------------------------------------------------------ 首页

    def _render_index(self) -> str:
        reports_dir = Path(self.directory) / "reports"
        existing = {f.name for f in reports_dir.glob("*.html")} if reports_dir.exists() else set()
        records = self._read_records()

        if not records:
            # 数据库缺失或读不出来时，退回按文件列。报告就在磁盘上，
            # 不能因为读不到库就假装什么都没有。
            if existing:
                body = '<ul class="cards-grid">' + "".join(
                    f'<li class="rcard"><div class="top"><div class="nm-box"><span class="nm">'
                    f'<a href="/reports/{html.escape(n)}">{html.escape(n)}</a>'
                    f"</span></div></div></li>"
                    for n in sorted(existing, reverse=True)
                ) + "</ul>"
                stat = f"{len(existing)} 份报告（数据库不可读，仅按文件列出）"
            else:
                body = ('<div class="empty">还没有任何记录<br>'
                        '第一次执行完成后这里会出现内容</div>')
                stat = "等待首次分析完成"
            return self._page(
                "GitHub AI Insight",
                '<div class="hero-panel"><div>'
                '<div class="hero-eyebrow">● CONTINUOUS REPOSITORY TELEMETRY</div>'
                '<h1>GitHub AI <span class="grad-text">Insight</span></h1>'
                f"<p class='sub'>{stat}</p></div></div>{body}",
            )

        pushed = [r for r in records if r.get("status") in ("pushed", "degraded")]
        backlog = [r for r in records if r.get("status") in ("skipped", "failed")]

        counts: dict[str, int] = {}
        for r in pushed:
            counts[self._cat_key(r)] = counts.get(self._cat_key(r), 0) + 1
        total_pushed = max(len(pushed), 1)
        cards = ""
        if counts:
            cat_items = []
            for key in CATEGORY_LABELS:
                if key not in counts:
                    continue
                cnt = counts[key]
                pct = cnt * 100.0 / total_pushed
                meta = _CATEGORY_META.get(key, _CATEGORY_META["other"])
                cat_items.append(
                    f'<a class="cat" href="/?cat={key}">'
                    '<div class="cat-top">'
                    f'<span class="cat-ico" style="background:{meta["tint"]};color:{meta["accent"]}">'
                    f'{meta["icon"]}</span>'
                    f'<span class="n">{cnt} 份</span></div>'
                    f'<div><div class="l">{CATEGORY_LABELS[key]}</div>'
                    f'<div class="cat-sub">{meta["sub"]}</div></div>'
                    '<div class="cat-foot">'
                    '<span class="cat-bar"><span class="cat-fill" '
                    f'style="width:{pct:.1f}%;background:{meta["accent"]}"></span></span>'
                    f'<span class="cat-pct">{pct:.1f}%</span></div></a>'
                )
            cards = (
                '<div class="sec-head">'
                f'<h2>领域分类 <span class="n">{len(cat_items)} 个方向</span></h2>'
                '</div><div class="cats">' + "".join(cat_items) + "</div>"
            )

        overview = self._render_overview(records, existing)
        sections = ([overview] if overview else []) + ([cards] if cards else [])
        if pushed:
            recent = "".join(self._row_html(r, existing) for r in pushed[:10])
            more = (f' <span class="hint">共 {len(pushed)} 份，按分类查看全部</span>'
                    if len(pushed) > 10 else "")
            sections.append(
                '<div class="sec-head">'
                f'<h2>最近报告 <span class="n">{len(pushed[:10])}</span>{more}</h2>'
                '<div class="filter-chips">'
                '<button class="chip-btn active" type="button" onclick="setTier(\'all\',this)">全部</button>'
                '<button class="chip-btn" type="button" onclick="setTier(\'high\',this)">≥ 80 高分精选</button>'
                '<button class="chip-btn" type="button" onclick="setTier(\'mid\',this)">&lt; 80 观察跟踪</button>'
                '</div></div>'
                f'<ul id="recent-grid" class="cards-grid">{recent}</ul>'
                '<div id="filter-empty" class="empty filter-empty">没有匹配当前筛选条件的报告</div>'
            )
        if backlog:
            top = max(float(r.get("total_score") or 0) for r in backlog)
            sections.append(
                f'<details id="backlog" class="blk"><summary><span class="sum-left">候补池 '
                f'<span class="b b-idle mono">{len(backlog)}</span>'
                f'<span class="hint">当日新项目低于 {top:.1f} 分时会从这里顶上，'
                f'点开展开</span></span><span class="chev">'
                '<span class="chev-closed">展开队列 ▾</span>'
                '<span class="chev-open">收起队列 ▴</span></span></summary>'
                '<ul id="backlog-grid" class="cards-grid">'
                + "".join(self._row_html(r, existing)
                          for r in sorted(backlog,
                                          key=lambda x: -(float(x.get("total_score") or 0))))
                + "</ul></details>")
        body = "".join(sections)
        stat = f"{len(records)} 个项目 · {len(existing)} 份报告"

        hero = (
            '<section class="hero-panel"><div>'
            '<div class="hero-eyebrow">● CONTINUOUS REPOSITORY TELEMETRY</div>'
            '<h1>GitHub AI <span class="grad-text">Insight</span></h1>'
            f"<p class='sub'>{stat} · 追踪高潜 AI 开源项目并自动生成深度技术研报</p></div>"
            '<div class="kpi-strip">'
            f'<div class="kpi-card"><span class="kpi-val">{len(records)}</span>'
            '<span class="kpi-lbl">追踪项目</span></div>'
            f'<div class="kpi-card"><span class="kpi-val kpi-green">{len(pushed)}</span>'
            '<span class="kpi-lbl">已出研报</span></div>'
            f'<a class="kpi-card" href="#backlog" onclick="openBacklog();return false;">'
            f'<span class="kpi-val kpi-amber">{len(backlog)}</span>'
            '<span class="kpi-lbl">候补评估池</span></a>'
            "</div></section>"
        )

        return self._page(
            "GitHub AI Insight",
            f"{hero}{body}",
            head=f"<script>{_FILTER_JS}</script>",
            topbar=self._topbar(active="home", backlog_count=len(backlog), show_search=True),
        )

    # ------------------------------------------------------------------ 分类页

    def _render_category(self, cat: str) -> str:
        if cat not in CATEGORY_LABELS:
            return self._page(
                "分类不存在",
                '<a class="back" href="/">← 返回首页</a>'
                '<div class="empty">没有这个分类</div>',
                topbar=self._topbar(active="cat", crumb="分类不存在"),
            )

        reports_dir = Path(self.directory) / "reports"
        existing = {f.name for f in reports_dir.glob("*.html")} if reports_dir.exists() else set()
        records = self._read_records()
        pushed_all = [r for r in records if r.get("status") in ("pushed", "degraded")]
        rows = [r for r in pushed_all if self._cat_key(r) == cat]

        counts: dict[str, int] = {}
        for r in pushed_all:
            counts[self._cat_key(r)] = counts.get(self._cat_key(r), 0) + 1

        label = CATEGORY_LABELS[cat]
        meta = _CATEGORY_META.get(cat, _CATEGORY_META["other"])

        switcher = '<div class="cat-switcher">' + "".join(
            f'<a class="cat-tab{" active" if k == cat else ""}" href="/?cat={k}">'
            f'{CATEGORY_LABELS[k]} <span class="n">{counts.get(k, 0)}</span></a>'
            for k in CATEGORY_LABELS if k in counts or k == cat
        ) + "</div>"

        if not rows:
            body = '<div class="empty">这个分类下还没有报告</div>'
        else:
            # 按月分组。records 已按时间倒序，月份标题天然从新到旧。
            months: list[tuple[str, list[dict]]] = []
            for r in rows:
                key = str(r.get("pushed_at") or r.get("fetched_at") or "")[:7]
                if not months or months[-1][0] != key:
                    months.append((key, []))
                months[-1][1].append(r)
            chunks = []
            for key, items in months:
                year, _, mon = key.partition("-")
                title = f"{year}年{int(mon)}月" if mon else key or "未知时间"
                chunks.append(
                    f'<div class="month"><div class="month-head"><h3 class="m">{title}</h3>'
                    '<span class="month-line"></span>'
                    f'<span class="month-cnt">{len(items)} 份</span></div>'
                    '<ul class="cards-grid">'
                    + "".join(self._row_html(r, existing, show_cat=False) for r in items)
                    + "</ul></div>"
                )
            body = "".join(chunks)

        banner = (
            '<div class="cat-banner">'
            '<div class="cat-banner-top">'
            f'<span class="cat-ico" style="background:{meta["tint"]};color:{meta["accent"]}">{meta["icon"]}</span>'
            f'<h1>{label}</h1>'
            f'<span class="b b-blk mono">{len(rows)} 份</span>'
            '</div>'
            f'<p class="sub">{meta["sub"]}</p>'
            '</div>'
        )
        toolbar = (
            '<div class="toolbar">'
            '<div class="q-wrap">'
            '<input class="q" placeholder="搜索本分类的报告…" oninput="flt(this.value)" autofocus>'
            '<button class="q-clear" type="button" onclick="clearQ(\'.q\')">ESC</button>'
            '</div>'
            '<div class="filter-chips">'
            '<button class="chip-btn active" type="button" onclick="setTier(\'all\',this)">全部评分</button>'
            '<button class="chip-btn" type="button" onclick="setTier(\'high\',this)">≥ 80 高分</button>'
            '<button class="chip-btn" type="button" onclick="setTier(\'mid\',this)">&lt; 80 观察</button>'
            '</div></div>'
            if rows else ""
        )

        return self._page(
            f"{label} · GitHub AI Insight",
            '<a class="back" href="/">← 返回首页</a>'
            f"{banner}{switcher}{toolbar}{body}"
            + ('<div id="filter-empty" class="empty filter-empty">没有匹配当前筛选条件的报告</div>' if rows else ""),
            head=f"<script>{_FILTER_JS}</script>",
            topbar=self._topbar(active="cat", crumb=label),
        )


def create_server(data_dir: Path, port: int, *, timezone_name: str = DEFAULT_TZ,
                  schedule_time: str | None = None) -> ThreadingHTTPServer:
    """schedule_time（HH:MM）只在常驻调度模式下传：页面据此判断「今天还没到点」
    还是「到点了却没跑」。单独 --serve 时没有调度器，不传。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "reports").mkdir(parents=True, exist_ok=True)
    handler = partial(ReportRequestHandler, directory=str(data_dir))
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        LOGGER.warning("未知时区 %r，运行概况按 %s 计算", timezone_name, DEFAULT_TZ)
        tz = ZoneInfo(DEFAULT_TZ)
    server.tz = tz  # type: ignore[attr-defined]
    # 「今天」的来源，测试里可以替换
    server.now_fn = lambda: datetime.now(tz)  # type: ignore[attr-defined]
    server.schedule_time = schedule_time  # type: ignore[attr-defined]
    # 服务（也就是调度器所在进程）的启动时刻：晚于今天的定时点启动，今天就不会再跑
    server.started_at = server.now_fn()  # type: ignore[attr-defined]
    return server


def serve_forever(data_dir: Path, port: int, *, timezone_name: str = DEFAULT_TZ) -> None:
    server = create_server(data_dir, port, timezone_name=timezone_name)
    LOGGER.info("报告 HTTP 服务已启动: http://0.0.0.0:%d/reports", port)
    server.serve_forever()


def start_background(data_dir: Path, port: int, *, timezone_name: str = DEFAULT_TZ,
                     schedule_time: str | None = None) -> ThreadingHTTPServer:
    """在后台线程启动，返回 server 以便调用方 shutdown()。"""
    server = create_server(data_dir, port, timezone_name=timezone_name,
                           schedule_time=schedule_time)
    thread = threading.Thread(target=server.serve_forever, name="report-http", daemon=True)
    thread.start()
    LOGGER.info("报告 HTTP 服务已启动（后台）: http://0.0.0.0:%d/reports", port)
    return server
