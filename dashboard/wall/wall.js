
(function(){
var MODS=['developer','liquidity','holders','volume','heat'];
var MODC={developer:'#a878ff',liquidity:'#22f0ff',holders:'#ffbe3d',volume:'#ff3ad6',heat:'#a8ff3e'};
var MODZH={developer:'开发者',liquidity:'流动性',holders:'持币',volume:'成交量',heat:'热度'};
var RANKC=['#ff3ad6','#a878ff','#4d8bff','#22f0ff','#35ff9a','#a8ff3e','#ffbe3d','#ff8a3d','#ff4b5c','#c0c8dc'];

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function isNil(n){return n===null||n===undefined||(typeof n==='number'&&isNaN(n));}
function f(n,d){if(isNil(n))return '—';if(d===undefined)d=2;return Number(n).toLocaleString('en-US',{maximumFractionDigits:d,minimumFractionDigits:0});}
function f2(n){return isNil(n)?'—':Number(n).toFixed(2);}
function macau(s){if(!s)return null;var d=new Date(s);if(isNaN(d))return s;var t=new Date(d.getTime()+8*3600*1000);return t.toISOString().slice(0,19).replace('T',' ');}
function hm(s){var m=macau(s);return m?m.slice(11):'—';}
function sum(o){var s=0;Object.keys(o||{}).forEach(function(k){s+=Number(o[k])||0;});return s;}

function panel(cls,color,title,sub,badge,body,style){
  return '<section class="pn '+cls+'" style="--c:'+color+(style?';'+style:'')+'"><div class="ph"><h2><i></i>'+title+(sub?' <small>'+sub+'</small>':'')+'</h2><span class="bd">'+badge+'</span></div>'+body+'</section>';
}

function roleColor(st){
  var s=String(st||'');
  if(/VETO|BLOCK/i.test(s))return '#ff4b5c';
  if(/UNDER/i.test(s))return '#ffbe3d';
  if(/锁定/.test(s))return '#a878ff';
  if(/观察/.test(s))return '#22f0ff';
  if(/正常/.test(s))return '#a8ff3e';
  return '#8b9bb8';
}

var POLL_MS = 5000;
var state = {
  data: null,
  source: 'init',
  lastOkAt: null,
  lastErr: null,
  polls: 0,
  fails: 0,
  fetchMs: null
};

function nowMacauParts(){
  var fmt = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Macau',
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
    hour12: false
  });
  var parts = {};
  fmt.formatToParts(new Date()).forEach(function(p){ if(p.type!=='literal') parts[p.type]=p.value; });
  return parts;
}
function nowMacauClock(){
  var p = nowMacauParts();
  return p.hour+':'+p.minute+':'+p.second;
}

function sourceLabel(src){
  if(src==='live') return {cls:'live', text:'LIVE · 代理拉取 desk.alanlau.cv'};
  if(src==='snapshot') return {cls:'snap', text:'SNAPSHOT · 代理退回本地快照（线上拉取失败）'};
  if(src==='local-file') return {cls:'snap', text:'SNAPSHOT · 直接读本地 dashboard.json（无代理）'};
  if(src==='error') return {cls:'err', text:'FETCH FAIL · 保留上一份真实数据'};
  return {cls:'snap', text:'INIT'};
}

function buildMarquee(D){
  var p=D.performance||{}, sig=D.signals||{}, ls=sig.latest_scan||{}, roles=D.roles||[];
  var cands=(sig.recent_candidates||[]).slice().sort(function(a,b){return (b.score||0)-(a.score||0);});
  var mkt=D.market||{};
  var items=[];
  items.push('PAPER ONLY');
  items.push('EXECUTION_ENABLED = '+String(D.execution_enabled).toUpperCase());
  items.push('NO WALLET · NO PRIVATE KEY · NO LIVE ORDERS');
  items.push('纸面余额 '+f2(p.balance_usdc)+' USDC');
  items.push('总盈亏 '+f2(p.total_pnl_usdc)+' USDC');
  items.push('持仓 '+f(sig.open_position_count,0)+' · 浮动 '+f2(sig.floating_pnl_usdc));
  if(mkt.ticker_display_only){
    items.push('市场观察 $' + mkt.ticker_display_only + ' 报告池流动性 $' + f(mkt.reported_pool_liquidity_usd,1) + ' · ' + (mkt.source||'DexScreener'));
  }
  items.push('扫描 '+(ls.scan_id||'—')+' · 发现 mint '+f(ls.discovery_mints_screened,0)+' · 已评分 '+f(ls.candidates_scored,0)+' · 达标 '+f(ls.score_eligible_count,0));
  cands.slice(0,8).forEach(function(c,i){
    items.push('#'+(i+1)+' $' + c.ticker_display_only + ' 分 '+f(c.score,2)+' · 流动性 $' + f(c.pool_liquidity_usd,0)+(c.threshold_met?' · 达标':' · 未达标'));
  });
  roles.forEach(function(r){ items.push(r.role+' · '+r.status); });
  var ss=ls.source_status||{};
  Object.keys(ss).forEach(function(k){
    var s=ss[k];
    items.push(k+' HTTP '+s.http_status+' · '+f(s.solana_items,0)+' 项 · '+f(s.response_ms,1)+'ms');
  });
  items.push('holders unknown 不计分 · 不补分');
  items.push('自动刷新 '+f(D.auto_refresh_seconds||5,0)+'s · 本页轮询 5s');
  var html = items.map(function(t){return '<span class="mi">'+esc(t)+'</span>';}).join('<span class="sep">◆</span>');
  return html + '<span class="sep">◆</span>' + html;
}

function render(D){
  var p=D.performance||{}, desk=D.desk||{}, sig=D.signals||{}, ls=sig.latest_scan||{}, roles=D.roles||[], act=D.activity||[];
  var cands=(sig.recent_candidates||[]).slice().sort(function(a,b){return (b.score||0)-(a.score||0);});
  var H=[];
  var refreshM=macau(D.refreshed_at_utc);

  // banner
  var sl=sourceLabel(state.source);
  var modeLine = sl.text;
  if(state.lastErr && state.source==='error') modeLine += ' · '+state.lastErr;
  else if(state.lastErr && state.source==='snapshot') modeLine += ' · 线上错误: '+state.lastErr;
  H.push('<div class="banner '+sl.cls+'"><span class="pulse"></span>▲ 纸面模拟盘 · PAPER ONLY · EXECUTION_ENABLED = <b>'+String(D.execution_enabled).toUpperCase()+'</b> · 无钱包 / 无私钥 / 无真实下单 · '+esc(modeLine)+' · 拉取 #'+state.polls+(state.fetchMs!=null?' · '+state.fetchMs+'ms':'')+' · 非真实成交 ▲</div>');

  // header
  var top=cands[0]||{};
  H.push('<div class="hdr">'+
    '<div class="brand"><div class="logo"><div class="mk"><i></i><i></i></div><h1>MEME DESK <span>//</span> PAPER TRADING WALL</h1></div>'+
      '<div class="zh">模拟交易台 · 六角色纸面流程 · 五模块信号评分 · 只读</div>'+
      '<div class="pills"><span class="pill g">READ ONLY</span><span class="pill r">EXECUTION OFF</span><span class="pill a">REAL MONEY: '+(D.real_money?'YES':'NO')+'</span><span class="pill c">JOURNAL '+f(desk.journal_records,0)+'</span></div></div>'+
    '<div class="hstat">'+
      hs('纸面余额 BALANCE','#a8ff3e',f2(p.balance_usdc),'USDC · 起始 '+f2(p.starting_balance_usdc))+
      hs('总盈亏 TOTAL PNL','#22f0ff',f2(p.total_pnl_usdc),'USDC · 已平纸面单 '+f(p.closed_paper_trades,0))+
      hs('胜率 WIN RATE','#ffbe3d',isNil(p.win_rate_pct)?'—':p.win_rate_pct+'%',isNil(p.win_rate_pct)?'unknown · 无已结算纸面单':'W '+f(p.wins,0)+' / L '+f(p.losses,0))+
      hs('最高候选分 TOP','#ff3ad6',f(top.score,2),'$'+esc(top.ticker_display_only||'—')+' · 门槛 '+f(ls.signal_score_threshold,0))+
      hs('达标 ELIGIBLE','#a878ff',f(ls.score_eligible_count,0),'评分 '+f(ls.candidates_scored,0)+' · 可交易 '+f(ls.trade_eligible_count,0))+
      hs('纸面持仓 OPEN','#4d8bff',f(sig.open_position_count,0),'浮动盈亏 '+f2(sig.floating_pnl_usdc)+' USDC')+
    '</div>'+
    '<div class="clock"><div class="k">LIVE CLOCK · 澳门时间 UTC+8</div><div class="t" id="liveClock">'+(nowMacauClock())+'</div><div class="d">数据刷新 <span id="dataStamp">'+esc(refreshM||'—')+'</span><br>扫描完成 '+esc(macau(ls.completed_at_utc))+' · 源 <b id="srcTag">'+esc(state.source)+'</b></div></div>'+
  '</div>');

  // scrolling marquee — content from real fields only
  H.push('<div class="marquee"><div class="lab">LIVE TAPE</div><div class="mask"><div class="track" id="marqueeTrack">'+buildMarquee(D)+'</div></div><div class="lab rlab">5s POLL</div></div>');

  // ---------- ROW 1 ----------
  // state circuit
  var rb='<div class="roles">'+roles.map(function(r){var c=roleColor(r.status);return '<div class="role" style="--rc:'+c+'"><div class="n">'+esc(r.role)+'</div><div class="zh">'+esc(r.label_zh)+'</div><div class="led"></div><div class="st">'+esc(r.status)+'</div><div class="tm">'+esc(r.latest_event_type||'无事件')+'<br>'+esc(r.latest_at_utc?macau(r.latest_at_utc).slice(5):'—')+'</div><div class="dt" title="'+esc(r.detail||'')+'">'+esc(r.detail||'')+'</div></div>';}).join('')+'</div>';
  rb+='<div style="margin-top:8px">'+planStrip(desk.plan_state_counts||{})+'</div>';

  // funnel
  var steps=[
    ['池子接收 pools_received',ls.pools_received,'#a878ff','#ff3ad6'],
    ['有交易对数据 pair data',ls.discovery_tokens_with_pair_data,'#ff3ad6','#4d8bff'],
    ['已筛选 screened',ls.discovery_mints_screened,'#4d8bff','#22f0ff'],
    ['通过年龄/流动性',ls.pools_passed_age_liquidity,'#22f0ff','#35ff9a'],
    ['入选评分 selected',ls.discovery_mints_selected,'#35ff9a','#a8ff3e'],
    ['已评分 scored',ls.candidates_scored,'#a8ff3e','#ffbe3d'],
    ['链上抽查 onchain',ls.onchain_candidates_scanned,'#ffbe3d','#ff8a3d'],
    ['达到门槛 ≥'+ls.signal_score_threshold,ls.score_eligible_count,'#ff4b5c','#ff4b5c'],
    ['纸面开仓 paper opens',ls.paper_positions_opened,'#ff3ad6','#ff3ad6']
  ];
  var mx=Math.max.apply(null,steps.map(function(s){return s[1]||0;}))||1;
  var fb='<div class="fn">'+steps.map(function(s){var w=(s[1]||0)/mx*100;return '<div class="r"><div class="l">'+esc(s[0])+'</div><div class="t"><div class="f" style="width:'+w+'%;--c1:'+s[2]+';--c2:'+s[3]+(w===0?';box-shadow:none':'')+'"></div></div><div class="v" style="color:'+(s[1]?'#fff':'#ff7a86')+'">'+f(s[1],0)+'</div></div>';}).join('')+'</div>';
  var fr=ls.filter_reasons||{};
  fb+='<div class="sect">DEXSCREENER 数据源状态</div><table class="mini"><tr><th>来源</th><th>状态</th><th class="r">HTTP</th><th class="r">Solana 项</th><th class="r">响应 ms</th></tr>'+(function(){var ss=ls.source_status||{};return Object.keys(ss).map(function(k){var s=ss[k];return '<tr><td>'+esc(k)+'</td><td style="color:'+(s.status==='ok'?'#a8ff3e':'#ff4b5c')+'">'+esc(s.status)+'</td><td class="r">'+esc(s.http_status)+'</td><td class="r">'+f(s.solana_items,0)+'</td><td class="r">'+f(s.response_ms,1)+'</td></tr>';}).join('');})()+'</table>';
  fb+='<div class="chips"><span class="chip">筛选淘汰 <b>'+f(ls.all_discovery_screen_failures,0)+'</b></span>'+Object.keys(fr).map(function(k){return '<span class="chip">'+esc(k)+' <b>'+f(fr[k],0)+'</b></span>';}).join('')+'<span class="chip">截断 truncated <b>'+f(ls.discovery_mints_truncated,0)+'</b></span><span class="chip">最低流动性 <b>$'+f(ls.min_pool_liquidity_usd,0)+'</b></span><span class="chip">最低池龄 <b>'+f(ls.min_pool_age_seconds,0)+'s</b></span></div>';

  // module matrix
  var mb='<div class="mx"><div></div>'+MODS.map(function(m){return '<div class="h" style="color:'+MODC[m]+'">'+m.toUpperCase()+' · '+f((ls.signal_weights_pct||{})[m],0)+'%<br><span style="font-weight:600">'+MODZH[m]+'</span></div>';}).join('');
  cands.forEach(function(c){
    mb+='<div class="tk" title="'+esc(c.ticker_display_only)+'">$'+esc(c.ticker_display_only)+'</div>';
    MODS.forEach(function(m){
      var mm=(c.modules||{})[m]||{};
      if(mm.status==='unknown'||isNil(mm.score)){mb+='<div class="c unk" title="'+esc(mm.unknown_reason||'unknown')+'">—</div>';}
      else{var col=MODC[m];var a=0.10+Math.min(1,mm.score/20)*0.75;mb+='<div class="c" style="background:'+hexA(col,a)+';color:#fff;text-shadow:0 0 6px '+col+'">'+f(mm.score,2)+'</div>';}
    });
  });
  mb+='</div><div class="legend"><span><i style="background:repeating-linear-gradient(135deg,rgba(255,190,61,.4) 0 4px,rgba(255,190,61,.08) 4px 8px)"></i>— = unknown，不计分、不重归一</span><span>单元格 = 模块得分（满分 20）</span><span>仅显示 recent_candidates '+cands.length+' 个</span></div>';


  // agent bus ring
  var bus='<div class="bus"><div>'+ringSVG(roles)+'</div><div class="busleg">'+roles.map(function(r){var c=roleColor(r.status);return '<div class="x"><span class="dot" style="background:'+c+';color:'+c+'"></span><span class="nm">'+esc(r.role)+'</span><span class="sv" style="color:'+c+'">'+esc(r.status)+'</span></div>';}).join('')+'<div class="note" style="margin-top:4px">本地隔离处理器 · 按日志刷新 · 非常驻后台进程</div></div></div>';
  bus+='<div class="sect">DECISION GATES · 决策闸门</div><div class="kv2" style="grid-template-columns:repeat(4,1fr)">'+
    qc('CHALLENGER 通过',f(ls.challenger_pass_count,0),'#ff4b5c')+qc('候选名单',f(ls.shortlist_count,0),'#ffbe3d')+qc('可交易',f(ls.trade_eligible_count,0),'#a878ff')+qc('纸面开仓',f(ls.paper_positions_opened,0),'#22f0ff')+'</div>';
  bus+='<div class="chips"><span class="chip">暂停新开仓 <b>'+String(ls.paused_new_positions)+'</b></span><span class="chip">钱包 <b>'+String(ls.wallet_present)+'</b></span><span class="chip">签名器 <b>'+String(ls.signer_present)+'</b></span><span class="chip">请求交易 <b>'+String(ls.transaction_requested)+'</b></span><span class="chip">execution <b style="color:#ff7a86">'+String(ls.execution_enabled)+'</b></span></div>';

  // relationship graph
  var gb=graphSVG(roles,desk,ls);

  // module status / unknown
  var sc=ls.module_status_counts||{}, ur=ls.module_unknown_rates_pct||{};
  var ub='<div style="display:flex;flex-direction:column;gap:7px">';
  MODS.forEach(function(m){var s=sc[m]||{};var tot=(s.known||0)+(s.partial||0)+(s.unknown||0)||1;
    ub+='<div style="display:grid;grid-template-columns:86px 1fr 128px;gap:8px;align-items:center"><div style="font-size:12px;font-weight:800;color:'+MODC[m]+'">'+m+'</div><div style="display:flex;height:16px;border:1px solid #172033;background:#0a0f1c;border-radius:2px;overflow:hidden">'+
      seg(s.known,tot,'#a8ff3e')+seg(s.partial,tot,MODC[m])+seg(s.unknown,tot,'#ff4b5c')+'</div><div style="font-size:11px;color:#b9c6de;text-align:right">unk '+f(ur[m],0)+'% · '+f(s.known,0)+'/'+f(s.partial,0)+'/'+f(s.unknown,0)+'</div></div>';
  });
  ub+='</div><div class="legend"><span><i style="background:#a8ff3e"></i>known</span><span><i style="background:#8b9bb8"></i>partial（彩色段）</span><span><i style="background:#ff4b5c"></i>unknown</span><span>右侧 known/partial/unknown</span></div>';
  var reasons=(ls.module_unknown_reason_counts||{}).holders||{};
  ub+='<div style="margin-top:8px;border-top:1px dashed #23304a;padding-top:6px"><div style="font-size:11px;color:var(--amber);font-weight:800;letter-spacing:.1em;margin-bottom:4px">HOLDERS UNKNOWN 原因</div>'+
    Object.keys(reasons).map(function(k){return '<div style="display:flex;justify-content:space-between;gap:8px;font-size:11.5px;padding:2px 0;color:#d6e0f2"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(k)+'">'+esc(k)+'</span><b style="color:var(--amber)">'+f(reasons[k],0)+'</b></div>';}).join('')+'</div>'+
    '<div class="sect" style="color:#c9d6ee">EVIDENCE GAPS · 证据缺口（计数）</div><table class="mini">'+MODS.map(function(m){var g=(ls.module_evidence_gap_counts||{})[m]||{};return Object.keys(g).map(function(k){return '<tr><td style="color:'+MODC[m]+';font-weight:800;width:78px">'+m+'</td><td style="color:#b9c6de" title="'+esc(k)+'">'+esc(k)+'</td><td class="r"><b>'+f(g[k],0)+'</b></td></tr>';}).join('');}).join('')+'</table>';

  // rpc
  var rs=ls.rpc_client_stats||{}, errs=rs.errors_by_reason||{};
  var rpc='<div class="kv2" style="grid-template-columns:repeat(4,1fr)"><div class="c"><div class="k">HTTP 请求</div><div class="v" style="color:#22f0ff">'+f(rs.http_attempts,0)+'</div></div><div class="c"><div class="k">逻辑调用</div><div class="v" style="color:#a878ff">'+f(rs.logical_calls,0)+'</div></div><div class="c"><div class="k">重试 RETRIES</div><div class="v" style="color:#ffbe3d">'+f(rs.retries,0)+'</div></div><div class="c"><div class="k">故障切换</div><div class="v" style="color:#ff3ad6">'+f(rs.failovers,0)+'</div></div></div>';
  var ek=Object.keys(errs), emax=Math.max.apply(null,ek.map(function(k){return errs[k];}).concat([1]));
  rpc+='<div style="margin-top:8px;display:flex;flex-direction:column;gap:4px">'+ek.map(function(k,i){var col=['#ff4b5c','#ffbe3d','#ff8a3d'][i%3];return '<div style="font-size:11.5px;color:#d6e0f2;display:flex;justify-content:space-between"><span>'+esc(k)+'</span><b style="color:'+col+'">'+f(errs[k],0)+'</b></div><div style="height:8px;background:#0a0f1c;border:1px solid #172033"><div style="height:100%;width:'+(errs[k]/emax*100)+'%;background:'+col+';box-shadow:0 0 8px '+col+'"></div></div>';}).join('')+'</div>';
  var mc=rs.method_calls||{};
  rpc+='<div style="display:grid;grid-template-columns:1.2fr 1fr;gap:10px;margin-top:6px"><table><tr><th>RPC 方法</th><th class="r">调用</th></tr>'+Object.keys(mc).map(function(k){return '<tr><td>'+esc(k)+'</td><td class="r">'+f(mc[k],0)+'</td></tr>';}).join('')+'</table>';
  var ea=rs.endpoint_attempts||{};
  rpc+='<table><tr><th>端点</th><th class="r">尝试</th></tr>'+Object.keys(ea).map(function(k){return '<tr><td style="font-size:10.5px">'+esc(k.replace('https://',''))+'</td><td class="r">'+f(ea[k],0)+'</td></tr>';}).join('')+'<tr><td>静态缓存 命中/未命中</td><td class="r">'+f(rs.static_cache_hits,0)+'/'+f(rs.static_cache_misses,0)+'</td></tr></table></div>';
  

  // quant
  var qb='<div class="kv2" style="grid-template-columns:repeat(4,1fr)">'+
    qc('余额',f2(p.balance_usdc),'#a8ff3e')+qc('总盈亏',f2(p.total_pnl_usdc),'#22f0ff')+qc('手续费',f2(p.fees_usdc),'#ffbe3d')+qc('已平仓',f(p.closed_paper_trades,0),'#ff3ad6')+
    qc('胜',f(p.wins,0),'#a8ff3e')+qc('负',f(p.losses,0),'#ff4b5c')+qc('平',f(p.breakeven,0),'#8b9bb8')+qc('胜率',isNil(p.win_rate_pct)?'—':p.win_rate_pct+'%','#ffbe3d')+'</div>';
  qb+='<div style="margin-top:4px">'+equitySVG(p)+'</div>';
  qb+='<div style="margin-top:2px">'+distSVG(ls)+'</div>';
  qb+='<div class="note" style="margin-top:2px">SL '+f(sig.stop_loss_pct,0)+'% · TP +'+f(sig.take_profit_pct,0)+'% · 持仓 '+f(sig.open_position_count,0)+' · 浮动 '+f2(sig.floating_pnl_usdc)+' · 仅日志中的纸面结算</div>';

  // ladder
  var lb='<div class="lad">'+cands.map(function(c,i){
    var segs=MODS.map(function(m){var mm=(c.modules||{})[m]||{};var v=isNil(mm.score)?0:mm.score;return '<div class="seg" style="width:'+(v)+'%;background:'+MODC[m]+';opacity:.9" title="'+m+' '+f(mm.score,2)+'"></div>';}).join('');
    var thr=c.threshold||ls.signal_score_threshold||65;
    return '<div class="lr"><div class="rk" style="--rc:'+RANKC[i%RANKC.length]+'">'+(i+1)+'</div><div class="tk">$'+esc(c.ticker_display_only)+'</div><div class="bar">'+segs+'<div class="thr" style="left:'+thr+'%"></div></div><div class="sc" style="color:'+RANKC[i%RANKC.length]+'">'+f(c.score,2)+'</div><div class="lq">$'+f(c.pool_liquidity_usd,0)+'</div></div>';
  }).join('')+'</div>';
  lb+='<div class="ladleg">'+MODS.map(function(m){return '<span><i style="background:'+MODC[m]+'"></i>'+m+'</span>';}).join('')+'<span><i style="background:#ffbe3d;width:3px"></i>门槛 '+f(ls.signal_score_threshold,0)+'</span><span>0–100 固定刻度 · holders unknown 无段 · 右侧总分 · 池流动性 USD</span></div>';

  // decision trace
  var tb='<table class="trace"><tr><th>#</th><th>候选</th><th class="r">总分</th><th class="r">门槛</th><th>达标</th><th>CHALLENGER</th><th>可交易</th><th class="r">已知%</th></tr>'+
    cands.map(function(c,i){return '<tr><td style="color:'+RANKC[i]+';font-weight:900">'+(i+1)+'</td><td><b>$'+esc(c.ticker_display_only)+'</b></td><td class="r"><b>'+f(c.score,2)+'</b></td><td class="r">'+f(c.threshold,0)+'</td><td style="color:'+(c.threshold_met?'#a8ff3e':'#ff7a86')+'">'+(c.threshold_met?'YES':'NO')+'</td><td style="color:#9fb0cc;font-size:10.5px" title="'+esc(c.challenger_decision)+' · risk '+esc(c.risk_decision)+'">'+esc(String(c.challenger_decision).replace('not_run_below_score_or_pool_screen','未运行·低于门槛'))+'</td><td style="color:'+(c.trade_eligible?'#a8ff3e':'#ff7a86')+'">'+(c.trade_eligible?'YES':'NO')+'</td><td class="r">'+f(c.known_weight_pct,0)+'</td></tr>';}).join('')+'</table>';
  tb+='<div class="note" style="margin-top:6px">RISK 决策：'+esc([...new Set(cands.map(function(c){return c.risk_decision;}))].join(', '))+' · 纸面开仓 '+cands.filter(function(c){return c.position_opened;}).length+' · 观察 '+esc(hm(cands[0]&&cands[0].observed_at_utc))+'</div>';

  // log
  var obs=act.filter(function(a){return a.event_type==='market_observation';}).slice().reverse();
  var lg='<div>'+liqSVG(obs,act)+'</div>';
  lg+='<div class="log" style="margin-top:6px">'+act.slice(0,24).map(function(a){return '<div class="lg'+(a.event_type==='spotter_signal'?' sig':'')+'"><span class="t">'+esc(hm(a.timestamp_utc))+'</span><span class="r">'+esc(a.role)+'</span><span class="s" title="'+esc(a.summary)+'">#'+a.sequence+' '+esc(a.event_type)+' · '+esc(a.summary)+'</span></div>';}).join('')+'</div>';

  H.push('<div class="grid rowA">'+
    panel('','#22f0ff','STATE CIRCUIT','六角色状态','PAPER',rb)+
    panel('','#ff3ad6','SCAN FUNNEL','最近扫描漏斗','SIGNAL',fb)+
    panel('','#a8ff3e','MODULE MATRIX','候选 × 五模块得分','SCORE',mb)+
    panel('','#ffbe3d','MODULE STATUS','证据状态 / unknown','DIAG',ub)+
  '</div>');
  H.push('<div class="grid rowB">'+
    '<div class="stack">'+panel('','#a878ff','AGENT BUS','六角色环形总线','ROLES',bus)+panel('','#ff4b5c','SOLANA RPC','链上请求与错误','RPC',rpc)+'</div>'+
    '<div class="stack">'+panel('','#ff3ad6','ROLE GRAPH','决策链路关系','FLOW',gb)+panel('','#a8ff3e','QUANT METRICS','纸面绩效 · 分数分布','LEDGER',qb)+'</div>'+
    '<div class="stack">'+panel('','#22f0ff','SCORE LADDER','候选五模块阶梯','TOP '+cands.length,lb)+panel('','#4d8bff','DECISION TRACE','候选决策追踪','TRACE',tb)+'</div>'+
    panel('','#ff3ad6','AGENT LOG','活动日志 · 观察带','JOURNAL',lg)+
  '</div>');

  H.push('<div class="foot"><span>数据源：<b id="footSrc">'+esc(state.source)+'</b> · 刷新 '+esc(refreshM)+'（澳门时间） · 每 5 秒拉取 · 线上 desk.alanlau.cv 未改动 · 本地只读代理，未部署</span><span>execution_enabled = <b style="color:#ff7a86">'+String(D.execution_enabled)+'</b> · wallet '+esc(desk.wallet_adapter)+' · signer '+esc(desk.signer)+' · 真实成交 '+f(desk.confirmed_real_fills,0)+' · 纸面模拟，非真实成交 · 快照未记录 HTTP 429，如实显示已记录的 RPC 错误</span></div>');

  document.getElementById('wall').innerHTML=H.join('');
}

function hs(k,c,v,s){return '<div class="hs" style="--c:'+c+'"><div class="k">'+k+'</div><div class="v" style="color:'+c+';text-shadow:0 0 16px '+hexA(c,.55)+'">'+v+'</div><div class="s">'+s+'</div></div>';}
function qc(k,v,c){return '<div class="c"><div class="k">'+k+'</div><div class="v" style="color:'+c+'">'+v+'</div></div>';}
function seg(n,tot,c){n=n||0;if(!n)return '';return '<div style="width:'+(n/tot*100)+'%;background:'+c+';box-shadow:0 0 8px '+c+'"></div>';}
function hexA(hex,a){var h=hex.replace('#','');var r=parseInt(h.slice(0,2),16),g=parseInt(h.slice(2,4),16),b=parseInt(h.slice(4,6),16);return 'rgba('+r+','+g+','+b+','+a.toFixed(3)+')';}

function planStrip(pc){
  var ks=Object.keys(pc);
  return '<div style="font-size:10.5px;color:var(--muted);letter-spacing:.1em;margin-bottom:4px">PLAN STATES · 计划状态计数</div><div style="display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:4px">'+ks.map(function(k){var v=pc[k];var on=v>0;return '<div style="border:1px solid '+(on?'#22f0ff':'#1a2438')+';border-radius:3px;padding:3px 4px;text-align:center;background:#070b14"><div style="font-family:Orbitron;font-weight:800;font-size:14px;color:'+(on?'#22f0ff':'#5d6b86')+'">'+v+'</div><div style="font-size:8.5px;color:#7f8dab;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="'+esc(k)+'">'+esc(k.replace(/_/g,' ').replace('AWAITING OPERATOR APPROVAL','AWAIT APPR').replace('PAPER SIMULATED','PAPER SIM'))+'</div></div>';}).join('')+'</div>';
}

function ringSVG(roles){
  var W=210,Hh=210,cx=105,cy=105,R=88,r=58;
  var n=roles.length,gap=0.06;
  var s='<svg viewBox="0 0 '+W+' '+Hh+'" width="'+W+'" height="'+Hh+'">';
  s+='<defs><filter id="gl"><feGaussianBlur stdDeviation="3" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>';
  // outer ticks
  for(var t=0;t<72;t++){var a=t/72*Math.PI*2;var x1=cx+Math.cos(a)*(R+8),y1=cy+Math.sin(a)*(R+8),x2=cx+Math.cos(a)*(R+(t%6===0?16:12)),y2=cy+Math.sin(a)*(R+(t%6===0?16:12));s+='<line x1="'+x1+'" y1="'+y1+'" x2="'+x2+'" y2="'+y2+'" stroke="'+(t%6===0?'#22f0ff':'#2a3a5c')+'" stroke-width="1"/>';}
  roles.forEach(function(ro,i){
    var a0=-Math.PI/2+i/n*Math.PI*2+gap, a1=-Math.PI/2+(i+1)/n*Math.PI*2-gap;
    var c=roleColor(ro.status);
    var p=arcPath(cx,cy,R,r,a0,a1);
    s+='<path d="'+p+'" fill="'+hexA(c,.55)+'" stroke="'+c+'" stroke-width="1.5" filter="url(#gl)"/>';
    // inner thin arc
    s+='<path d="'+arcPath(cx,cy,r-6,r-10,a0,a1)+'" fill="'+c+'"/>';
    var am=(a0+a1)/2, lx=cx+Math.cos(am)*(R+r)/2, ly=cy+Math.sin(am)*(R+r)/2;
    s+='<text x="'+lx+'" y="'+(ly+4)+'" fill="#fff" font-size="11" font-weight="800" text-anchor="middle" font-family="Geist Mono">0'+(i+1)+'</text>';
  });
  s+='<circle cx="'+cx+'" cy="'+cy+'" r="'+(r-16)+'" fill="#070a12" stroke="#22f0ff" stroke-width="1" opacity=".95"/>';
  s+='<text x="'+cx+'" y="'+(cy-2)+'" fill="#a8ff3e" font-size="24" font-weight="900" text-anchor="middle" font-family="Orbitron" filter="url(#gl)">PAPER</text>';
  s+='<text x="'+cx+'" y="'+(cy+18)+'" fill="#9fb0cc" font-size="10" text-anchor="middle" letter-spacing="2" font-family="Geist Mono">NO EXECUTION</text>';
  s+='</svg>';
  return s;
}
function arcPath(cx,cy,R,r,a0,a1){
  var x0=cx+Math.cos(a0)*R,y0=cy+Math.sin(a0)*R,x1=cx+Math.cos(a1)*R,y1=cy+Math.sin(a1)*R;
  var x2=cx+Math.cos(a1)*r,y2=cy+Math.sin(a1)*r,x3=cx+Math.cos(a0)*r,y3=cy+Math.sin(a0)*r;
  var big=(a1-a0)>Math.PI?1:0;
  return 'M'+x0+' '+y0+' A'+R+' '+R+' 0 '+big+' 1 '+x1+' '+y1+' L'+x2+' '+y2+' A'+r+' '+r+' 0 '+big+' 0 '+x3+' '+y3+' Z';
}

function graphSVG(roles,desk,ls){
  var W=500,Hh=330,cx=250,cy=160;
  var s='<svg viewBox="0 0 '+W+' '+Hh+'" width="100%" height="100%" style="flex:1;min-height:0" preserveAspectRatio="xMidYMid meet">';
  s+='<defs><filter id="g2"><feGaussianBlur stdDeviation="3.5" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter><radialGradient id="orb"><stop offset="0" stop-color="#ffffff"/><stop offset=".55" stop-color="#e6f4ff"/><stop offset="1" stop-color="#8fc4ff"/></radialGradient></defs>';
  // background particles (decorative)
  for(var i=0;i<90;i++){var px=(i*97)%W, py=(i*53+17)%Hh; s+='<circle cx="'+px+'" cy="'+py+'" r="1" fill="#3a4d78" opacity=".55"/>';}
  for(var rr=70;rr<=140;rr+=35){s+='<ellipse cx="'+cx+'" cy="'+cy+'" rx="'+(rr*1.55)+'" ry="'+rr+'" fill="none" stroke="#1d2a47" stroke-dasharray="2 5"/>';}
  var pos=[[70,70],[250,52],[432,70],[440,222],[250,236],[62,222]];
  var order=['SPOTTER','RESEARCHER','CHALLENGER','RISK MANAGER','ORDER OPERATOR','RECORDER'];
  var byName={};roles.forEach(function(r){byName[r.role]=r;});
  // pipeline links between consecutive roles
  for(var j=0;j<order.length;j++){
    var a=pos[j], b=pos[(j+1)%order.length];
    var col=['#22f0ff','#ffbe3d','#ff4b5c','#a878ff','#a8ff3e','#ff3ad6'][j];
    s+='<path d="M'+a[0]+' '+a[1]+' Q'+cx+' '+cy+' '+b[0]+' '+b[1]+'" fill="none" stroke="'+col+'" stroke-width="1.6" opacity=".75"/>';
  }
  order.forEach(function(nm,j){
    var r=byName[nm]||{status:'—'};var c=roleColor(r.status);var q=pos[j];
    s+='<line x1="'+cx+'" y1="'+cy+'" x2="'+q[0]+'" y2="'+q[1]+'" stroke="'+c+'" stroke-width="1" opacity=".45" stroke-dasharray="4 4"/>';
  });
  // center orb
  s+='<circle cx="'+cx+'" cy="'+cy+'" r="58" fill="url(#orb)" filter="url(#g2)"/>';
  s+='<ellipse cx="'+(cx-17)+'" cy="'+(cy-12)+'" rx="6" ry="14" fill="#05070e"/><ellipse cx="'+(cx+17)+'" cy="'+(cy-12)+'" rx="6" ry="14" fill="#05070e"/>';
  s+='<rect x="'+(cx-34)+'" y="'+(cy+22)+'" width="68" height="16" rx="3" fill="#05070e"/><text x="'+cx+'" y="'+(cy+34)+'" fill="#a8ff3e" font-size="10" font-weight="800" text-anchor="middle" font-family="Geist Mono">PAPER ONLY</text>';
  order.forEach(function(nm,j){
    var r=byName[nm]||{status:'—',label_zh:''};var c=roleColor(r.status);var q=pos[j];
    s+='<circle cx="'+q[0]+'" cy="'+q[1]+'" r="27" fill="'+hexA(c,.25)+'" stroke="'+c+'" stroke-width="2" filter="url(#g2)"/>';
    s+='<circle cx="'+q[0]+'" cy="'+q[1]+'" r="20" fill="'+c+'" opacity=".9"/>';
    s+='<text x="'+q[0]+'" y="'+(q[1]+4)+'" fill="#05070e" font-size="10" font-weight="900" text-anchor="middle" font-family="Geist Mono">'+esc((r.label_zh||nm).slice(0,3))+'</text>';
    var below = q[1] > cy;
    var ly = below? q[1]+42 : q[1]-36;
    s+='<text x="'+q[0]+'" y="'+ly+'" fill="#eaf2ff" font-size="11" font-weight="800" text-anchor="middle" font-family="Geist Mono">'+esc(nm)+'</text>';
    s+='<text x="'+q[0]+'" y="'+(below? ly+14 : ly-13)+'" fill="'+c+'" font-size="11" font-weight="900" text-anchor="middle" font-family="Geist Mono">'+esc(r.status)+'</text>';
  });
  s+='</svg>';
  return s;
}

function equitySVG(p){
  var W=420,Hh=118,curve=p.balance_curve||[];
  var s='<svg viewBox="0 0 '+W+' '+Hh+'" width="100%" height="'+Hh+'">';
  s+='<text x="0" y="11" fill="#9fb0cc" font-size="10.5" font-family="Geist Mono" letter-spacing="1">PAPER EQUITY · 纸面权益曲线</text>';
  for(var g=0;g<4;g++){var y=24+g*22;s+='<line x1="40" y1="'+y+'" x2="'+W+'" y2="'+y+'" stroke="#141d30"/>';}
  if(curve.length===1){
    var v=curve[0].balance_usdc, y=56;
    s+='<line x1="40" y1="'+y+'" x2="'+(W-10)+'" y2="'+y+'" stroke="#a8ff3e" stroke-width="3" style="filter:drop-shadow(0 0 5px #a8ff3e)"/>';
    s+='<circle cx="40" cy="'+y+'" r="6" fill="#a8ff3e"/>';
    s+='<polygon points="40,'+(y)+' '+(W-10)+','+(y)+' '+(W-10)+',92 40,92" fill="rgba(168,255,62,.07)"/>';
    s+='<line x1="40" y1="92" x2="'+(W-10)+'" y2="92" stroke="#2a3a5c"/>';
    s+='<text x="2" y="96" fill="#7f8dab" font-size="10.5" font-family="Geist Mono">0</text>';
    s+='<text x="2" y="'+(y+4)+'" fill="#a8ff3e" font-size="11" font-family="Geist Mono">'+f2(v)+'</text>';
    s+='<text x="'+(W-10)+'" y="'+(y-8)+'" fill="#d6e0f2" font-size="11" text-anchor="end" font-family="Geist Mono">'+f2(v)+' USDC</text>';
    s+='<text x="40" y="'+(Hh-14)+'" fill="#9fb0cc" font-size="10.5" font-family="Geist Mono">'+esc(curve[0].label||'')+'</text>';
    s+='<text x="40" y="'+(Hh-1)+'" fill="#ffbe3d" font-size="10.5" font-family="Geist Mono">balance_curve 仅 1 个真实点（起始纸面余额）· 无已结算纸面单 · 不补画走势</text>';
  } else if(curve.length>1){
    var vals=curve.map(function(c){return c.balance_usdc;});var mn=Math.min.apply(null,vals),mx=Math.max.apply(null,vals),sp=Math.max(1e-9,mx-mn);
    var pts=vals.map(function(vv,i){return (30+i*(W-40)/(vals.length-1))+','+(82-(vv-mn)/sp*58);}).join(' ');
    s+='<polyline points="'+pts+'" fill="none" stroke="#a8ff3e" stroke-width="2.5"/>';
  } else { s+='<text x="30" y="52" fill="#ffbe3d" font-size="12">无权益曲线数据</text>'; }
  s+='</svg>';
  return s;
}

function distSVG(ls){
  var d=ls.score_distribution||{}, ks=Object.keys(d);
  var W=420,Hh=130,base=106,top=34,mx=Math.max.apply(null,ks.map(function(k){return d[k];}).concat([1]));
  var bw=(W-10)/ks.length;
  var cols=['#4d8bff','#22f0ff','#a878ff','#ff3ad6','#ffbe3d','#ff8a3d','#a8ff3e'];
  var s='<svg viewBox="0 0 '+W+' '+Hh+'" width="100%" height="'+Hh+'">';
  s+='<text x="0" y="11" fill="#9fb0cc" font-size="10.5" font-family="Geist Mono" letter-spacing="1">SCORE DISTRIBUTION · 本次 '+f(ls.candidates_scored,0)+' 个评分 · min '+f(ls.score_min,1)+' / 中位 '+f(ls.score_median,2)+' / max '+f(ls.score_max,1)+'</text>';
  ks.forEach(function(k,i){
    var h=(d[k]/mx)*(base-top), x=6+i*bw, col=cols[i%cols.length];
    var thr = /^(65|75|85)/.test(k);
    s+='<rect x="'+(x+6)+'" y="'+(base-h)+'" width="'+(bw-12)+'" height="'+h+'" fill="'+hexA(col,.75)+'" stroke="'+col+'" style="'+(h?'filter:drop-shadow(0 0 5px '+col+')':'')+'"/>';
    s+='<text x="'+(x+bw/2)+'" y="'+(base-h-4)+'" fill="'+(d[k]?'#fff':'#5d6b86')+'" font-size="12" font-weight="800" text-anchor="middle" font-family="Orbitron">'+d[k]+'</text>';
    s+='<text x="'+(x+bw/2)+'" y="'+(base+14)+'" fill="'+(thr?'#ffbe3d':'#9fb0cc')+'" font-size="10.5" text-anchor="middle" font-family="Geist Mono">'+esc(k)+'</text>';
  });
  s+='<line x1="4" y1="'+base+'" x2="'+(W-4)+'" y2="'+base+'" stroke="#2a3a5c"/>';
  s+='</svg>';
  return s;
}

function liqSVG(obs,act){
  var W=540,Hh=118,vals=obs.map(function(a){var m=/\$([0-9.]+)/.exec(a.summary||'');return m?Number(m[1]):null;});
  var s='<svg viewBox="0 0 '+W+' '+Hh+'" width="100%" height="'+Hh+'">';
  s+='<text x="0" y="11" fill="#9fb0cc" font-size="10.5" font-family="Geist Mono" letter-spacing="1">OBSERVATION TAPE · Bonk 报告池流动性（'+obs.length+' 条观察，按时间）</text>';
  var ok=vals.filter(function(v){return v!==null;});
  if(!ok.length){s+='<text x="0" y="60" fill="#ffbe3d">无观察数据</text></svg>';return s;}
  var mx=Math.max.apply(null,ok), base=98, top=22, bw=(W-4)/vals.length;
  vals.forEach(function(v,i){
    if(v===null)return;
    var h=(v/mx)*(base-top);
    var col = v>100000?'#ff3ad6':(v>50000?'#a878ff':'#22f0ff');
    s+='<rect x="'+(2+i*bw+1)+'" y="'+(base-h)+'" width="'+(bw-2)+'" height="'+h+'" fill="'+hexA(col,.8)+'" stroke="'+col+'" stroke-width=".6"/>';
  });
  s+='<text x="'+(W-2)+'" y="'+(top+2)+'" fill="#ff7ae4" font-size="10.5" text-anchor="end" font-family="Geist Mono">max $'+f(mx,0)+'</text>';
  s+='<line x1="0" y1="'+base+'" x2="'+W+'" y2="'+base+'" stroke="#2a3a5c"/>';
  s+='<text x="0" y="'+(Hh-4)+'" fill="#7f8dab" font-size="10" font-family="Geist Mono">'+esc(hm(obs[0].timestamp_utc))+'</text>';
  s+='<text x="'+W+'" y="'+(Hh-4)+'" fill="#7f8dab" font-size="10" text-anchor="end" font-family="Geist Mono">'+esc(hm(obs[obs.length-1].timestamp_utc))+'</text>';
  s+='</svg>';
  return s;
}

function applyRender(D){
  render(D);
  tickClock();
}

function tickClock(){
  var el = document.getElementById('liveClock');
  if(el) el.textContent = nowMacauClock();
}

function fetchDashboard(){
  var t0 = performance.now();
  return fetch('../dashboard.json?ts='+Date.now(), {cache:'no-store'}).then(function(r){
    var src = r.headers.get('X-Meme-Desk-Source');
    if(!src){
      src = 'local-file';
    }
    if(!r.ok) throw Object.assign(new Error('http '+r.status), {source: src});
    return r.json().then(function(D){
      return {D:D, source:src, ms: Math.round(performance.now()-t0)};
    });
  });
}

function pollOnce(){
  return fetchDashboard().then(function(res){
    state.data = res.D;
    state.source = res.source;
    state.lastOkAt = new Date().toISOString();
    state.lastErr = null;
    state.polls += 1;
    state.fetchMs = res.ms;
    applyRender(res.D);
  }).catch(function(e){
    state.fails += 1;
    state.lastErr = String(e.message||e);
    state.polls += 1;
    if(state.data){
      state.source = 'error';
      applyRender(state.data);
    } else {
      document.getElementById('wall').innerHTML =
        '<div class="banner err"><span class="pulse"></span>▲ 无法读取 ./dashboard.json（'+esc(state.lastErr)+'）。请运行：python3 serve_wall.py ▲</div>';
    }
  });
}

function boot(){
  if(!document.getElementById('scanfx')){
    var fx=document.createElement('div');
    fx.id='scanfx';
    fx.className='scanfx';
    document.body.appendChild(fx);
  }
  setInterval(tickClock, 1000);
  pollOnce();
  setInterval(pollOnce, POLL_MS);
}
boot();
})();
