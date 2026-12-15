/* ============================================================
   SimMarket 前端逻辑 · 交易终端
   纯原生 JS，无框架、无 CDN。
   ============================================================ */

(function () {
  'use strict';

  const S = {
    token: localStorage.getItem('simmarket_token') || '',
    user: null,
    symbols: [],
    quotes: {},
    symbol: localStorage.getItem('simmarket_symbol') || 'BTC/USDT',
    account: null,
    orders: [],
    trades: [],
    depth: null,
    klines: [],
    side: 'buy',
    direction: 'long',       // long 做多 | short 做空
    tab: 'positions',
    clock: null,
    search: '',
    timer: null,
    busy: false,
  };

  const $ = (id) => document.getElementById(id);

  // ============================================================ 工具
  function esc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function money(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function priceText(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n === 0) return '—';
    if (n >= 1000) return n.toFixed(2);
    if (n >= 1) return n.toFixed(3);
    if (n >= 0.01) return n.toFixed(5);
    return n.toFixed(8);
  }

  function qtyText(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n === 0) return '0';
    const abs = Math.abs(n);
    if (abs >= 1e9) return (n / 1e9).toFixed(2) + 'B';
    if (abs >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (abs >= 1e4) return n.toLocaleString('zh-CN', { maximumFractionDigits: 0 });
    if (abs >= 1) return n.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
    return n.toFixed(8).replace(/0+$/, '').replace(/\.$/, '');
  }

  function pct(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return (n > 0 ? '+' : '') + n.toFixed(2) + '%';
  }

  function pnlClass(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n === 0) return 'flat';
    return n > 0 ? 'up' : 'down';
  }

  function toast(message, kind) {
    const wrap = $('toastWrap');
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = message;
    wrap.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transition = 'opacity .25s';
      setTimeout(() => el.remove(), 260);
    }, 3200);
  }

  function sma(values, period) {
    const out = new Array(values.length).fill(null);
    let sum = 0;
    for (let i = 0; i < values.length; i++) {
      sum += values[i];
      if (i >= period) sum -= values[i - period];
      if (i >= period - 1) out[i] = sum / period;
    }
    return out;
  }

  // ============================================================ 接口
  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (S.token) opts.headers['Authorization'] = 'Bearer ' + S.token;
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(path, opts);
    let data = null;
    try {
      data = await resp.json();
    } catch (e) {
      throw new Error('服务返回了无法解析的内容');
    }
    if (resp.status === 401 && !path.startsWith('/api/auth')) {
      openLogin('登录已过期，请重新登录');
      throw new Error('登录已过期');
    }
    if (!resp.ok || data.ok === false) {
      const msg = (data && data.error && data.error.message) || ('请求失败（' + resp.status + '）');
      throw new Error(msg);
    }
    return data;
  }

  // ============================================================ 初始化
  async function init() {
    bindEvents();
    await loadSymbols();
    if (S.token) {
      try {
        const me = await api('/api/auth/me');
        S.user = me.user;
        applyUser();
      } catch (e) {
        S.token = '';
        localStorage.removeItem('simmarket_token');
      }
    }
    if (!S.token) {
      const ok = await tryDemoLogin();
      if (!ok) openLogin('');
    }
    if (S.token) await boot();
  }

  async function tryDemoLogin() {
    try {
      const res = await api('/api/auth/login', {
        method: 'POST', body: { username: 'demo', password: 'demo123456' },
      });
      setSession(res);
      return true;
    } catch (e) {
      try {
        const res = await api('/api/auth/register', {
          method: 'POST',
          body: { username: 'demo', password: 'demo123456', display_name: '演示账户' },
        });
        setSession(res);
        return true;
      } catch (err) {
        return false;
      }
    }
  }

  function setSession(res) {
    S.token = res.token;
    S.user = res.user;
    localStorage.setItem('simmarket_token', S.token);
    applyUser();
    $('loginModal').classList.add('hidden');
  }

  function applyUser() {
    if (!S.user) return;
    $('userName').textContent = S.user.display_name || S.user.username;
    const isAdmin = S.user.role === 'admin';
    // 控制台（调试台 + 用户资金）是独立页面 /admin，这里只留一个入口
    $('btnAdmin').classList.toggle('hidden', !isAdmin);
  }

  async function boot() {
    if (!S.symbols.find((s) => s.symbol === S.symbol)) {
      S.symbol = S.symbols.length ? S.symbols[0].symbol : 'BTC/USDT';
    }
    renderMarket();
    await refreshAll(true);
    if (S.timer) clearInterval(S.timer);
    S.timer = setInterval(() => refreshAll(false), 2000);
  }

  async function refreshAll(full) {
    try {
      const [quotes, account, orders, trades, clock, sentiment] = await Promise.all([
        api('/api/market/quotes'),
        api('/api/account'),
        api('/api/orders?limit=40'),
        api('/api/trades?limit=40'),
        api('/api/market/clock'),
        api('/api/market/sentiment'),
      ]);
      S.quotes = {};
      (quotes.items || []).forEach((q) => { S.quotes[q.symbol] = q; });
      S.account = account;
      S.orders = orders.items || [];
      S.trades = trades.items || [];
      S.clock = clock;
      S.sentiment = sentiment.sentiment || null;

      const [depth, klines] = await Promise.all([
        api('/api/market/depth?symbol=' + encodeURIComponent(S.symbol)),
        api('/api/market/klines?symbol=' + encodeURIComponent(S.symbol) + '&limit=160'),
      ]);
      S.depth = depth;
      S.klines = klines.items || [];

      renderMarket();
      renderHead();
      renderBook();
      renderChart();
      renderAccount();
      renderSentiment();
      renderPositions();
      renderOrders();
      renderTrades();
      renderClock();
      if (full) $('chartEmpty').classList.add('hidden');
    } catch (err) {
      if (err.message !== '登录已过期') console.warn(err);
    }
  }

  // ============================================================ 渲染：市场
  async function loadSymbols() {
    try {
      const res = await api('/api/market/symbols');
      S.symbols = res.items || [];
    } catch (e) {
      S.symbols = [];
    }
  }

  function renderMarket() {
    const keyword = S.search.trim().toLowerCase();
    const list = S.symbols.filter((s) => {
      if (!keyword) return true;
      return s.symbol.toLowerCase().includes(keyword) ||
        (s.name || '').toLowerCase().includes(keyword);
    });
    const box = $('marketList');
    if (!list.length) {
      box.innerHTML = '<div class="empty">没有匹配的币种</div>';
      return;
    }
    box.innerHTML = list.map((s) => {
      const q = S.quotes[s.symbol] || s;
      return `
        <div class="market-row${s.symbol === S.symbol ? ' active' : ''}" data-symbol="${esc(s.symbol)}">
          <span class="m-symbol">${esc(s.base || s.symbol)}<span class="muted">/USDT</span></span>
          <span class="m-price">${priceText(q.last)}</span>
          <span class="m-name">${esc(s.name)}</span>
          <span class="m-change ${pnlClass(q.change_pct)}">${pct(q.change_pct)}</span>
        </div>`;
    }).join('');
    box.querySelectorAll('.market-row').forEach((row) => {
      row.addEventListener('click', () => selectSymbol(row.dataset.symbol));
    });

    const up = S.symbols.filter((s) => (S.quotes[s.symbol] || {}).change_pct > 0).length;
    $('marketHint').textContent = `${S.symbols.length} 个 · 涨 ${up}`;
  }

  function selectSymbol(symbol) {
    if (S.symbol === symbol) return;
    S.symbol = symbol;
    localStorage.setItem('simmarket_symbol', symbol);
    $('orderPrice').value = '';
    const q = S.quotes[symbol];
    if (q) $('orderPrice').value = q.last;
    updateSubmitLabel();
    renderMarket();
    renderHead();
    refreshAll(false);
  }

  function renderHead() {
    const q = S.quotes[S.symbol];
    const meta = S.symbols.find((s) => s.symbol === S.symbol) || {};
    $('headSymbol').textContent = S.symbol;
    $('headName').textContent = meta.name || '';
    $('chartSymbol').textContent = S.symbol;
    if (!q) return;
    $('headLast').textContent = priceText(q.last);
    $('headLast').className = pnlClass(q.change_pct);
    $('headChange').textContent = pct(q.change_pct);
    $('headChange').className = pnlClass(q.change_pct);
    $('headStats').textContent =
      `24h 高 ${priceText(q.high)}　低 ${priceText(q.low)}　量 ${qtyText(q.volume)}`;
  }

  // ============================================================ 渲染：盘口
  function renderBook() {
    const book = S.depth;
    if (!book || book.symbol !== S.symbol) return;
    $('spreadHint').textContent = '价差 ' + (book.spread_bps || 0).toFixed(2) + ' bp';
    $('bookLast').textContent = priceText(book.last);
    const q = S.quotes[S.symbol] || {};
    $('bookChange').textContent = pct(q.change_pct);
    $('bookChange').className = pnlClass(q.change_pct);

    const maxQty = Math.max(
      ...(book.asks || []).map((l) => l.qty),
      ...(book.bids || []).map((l) => l.qty), 1);

    const row = (level, side) => `
      <div class="book-row ${side}" data-price="${level.price}">
        <span class="depth" style="width:${Math.min(100, level.qty / maxQty * 100)}%"></span>
        <span>${priceText(level.price)}</span>
        <span>${qtyText(level.qty)}</span>
      </div>`;

    $('bookAsks').innerHTML = (book.asks || []).slice(0, 7).reverse()
      .map((l) => row(l, 'ask')).join('');
    $('bookBids').innerHTML = (book.bids || []).slice(0, 7)
      .map((l) => row(l, 'bid')).join('');

    document.querySelectorAll('.book-row').forEach((el) => {
      el.addEventListener('click', () => {
        $('orderPrice').value = el.dataset.price;
        updateAmount();
      });
    });
  }

  // ============================================================ 渲染：图表
  function cssVar(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function renderChart() {
    const canvas = $('klineChart');
    const wrap = canvas.parentElement;
    const bars = S.klines;
    if (!bars.length) return;

    const cssWidth = wrap.clientWidth || 640;
    const cssHeight = Math.max(200, canvas.clientHeight || 300);
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(cssWidth * dpr);
    canvas.height = Math.round(cssHeight * dpr);
    canvas.style.width = cssWidth + 'px';
    canvas.style.height = cssHeight + 'px';

    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssWidth, cssHeight);

    const pad = { left: 68, right: 16, top: 14, bottom: 24 };
    const plotW = cssWidth - pad.left - pad.right;
    const plotH = cssHeight - pad.top - pad.bottom;

    let minY = Math.min(...bars.map((b) => b.low));
    let maxY = Math.max(...bars.map((b) => b.high));
    const padY = (maxY - minY) * 0.07 || 1;
    minY -= padY; maxY += padY;

    const toY = (v) => pad.top + (1 - (v - minY) / (maxY - minY)) * plotH;
    const step = plotW / bars.length;
    const toX = (i) => pad.left + step * (i + 0.5);

    // 网格
    ctx.font = '10px ui-monospace, Consolas, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const value = minY + ((maxY - minY) * i) / 4;
      const y = toY(value);
      ctx.strokeStyle = cssVar('--border-soft', '#EFE8DD');
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(cssWidth - pad.right, y);
      ctx.stroke();
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(priceText(value), pad.left - 8, y);
    }

    // X 轴日期
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const labels = Math.min(6, Math.max(2, Math.floor(plotW / 110)));
    for (let i = 0; i < labels; i++) {
      const idx = Math.floor((bars.length - 1) * (labels === 1 ? 0 : i / (labels - 1)));
      const d = new Date(bars[idx].ts * 1000);
      const p2 = (v) => String(v).padStart(2, '0');
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(p2(d.getMonth() + 1) + '-' + p2(d.getDate()), toX(idx), cssHeight - pad.bottom + 7);
    }

    // K 线
    const upColor = cssVar('--up', '#B4452F');
    const downColor = cssVar('--down', '#2F6B4F');
    const bodyW = Math.max(1, step * 0.62);
    bars.forEach((bar, i) => {
      const rising = bar.close >= bar.open;
      const color = rising ? upColor : downColor;
      const x = toX(i);
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, toY(bar.high));
      ctx.lineTo(x, toY(bar.low));
      ctx.stroke();
      const yOpen = toY(bar.open);
      const yClose = toY(bar.close);
      ctx.fillRect(x - bodyW / 2, Math.min(yOpen, yClose), bodyW,
        Math.max(1, Math.abs(yClose - yOpen)));
    });

    // 均线
    const closes = bars.map((b) => b.close);
    const drawMa = (series, color) => {
      ctx.beginPath();
      let started = false;
      series.forEach((v, i) => {
        if (v == null) return;
        const x = toX(i), y = toY(v);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      });
      if (!started) return;
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.3;
      ctx.stroke();
    };
    drawMa(sma(closes, 7), cssVar('--warn', '#A8792B'));
    drawMa(sma(closes, 25), cssVar('--accent-text', '#A94E30'));

    // 最新价虚线
    const last = bars[bars.length - 1].close;
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = cssVar('--accent-line', 'rgba(201,100,66,.38)');
    ctx.beginPath();
    ctx.moveTo(pad.left, toY(last));
    ctx.lineTo(cssWidth - pad.right, toY(last));
    ctx.stroke();
    ctx.setLineDash([]);

    $('chartLegend').innerHTML = [
      ['MA7', cssVar('--warn', '#A8792B')],
      ['MA25', cssVar('--accent-text', '#A94E30')],
    ].map(([label, color]) => `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${color}"></span>${label}
      </span>`).join('');
  }

  // ============================================================ 渲染：账户 / 表格
  function renderAccount() {
    const acc = S.account;
    if (!acc) return;
    $('accTotal').textContent = money(acc.total_asset);
    $('accCash').textContent = money(acc.cash);
    $('accFrozen').textContent = money(acc.frozen_cash);
    $('accMv').textContent = money(acc.market_value);
    $('accLong').textContent = money(acc.long_value || 0);
    $('accShort').textContent = money(acc.short_value || 0);
    $('accPnl').textContent = (acc.total_pnl >= 0 ? '+' : '') + money(acc.total_pnl);
    $('accPnl').className = pnlClass(acc.total_pnl);
    $('accFee').textContent = money(acc.total_fee);

    // ---------------- 杠杆 / 负债 / 保证金率 ----------------
    const lev = Number(acc.leverage || 1);
    $('accLeverage').textContent = lev + 'x';
    $('accLeverage').className = lev > 1 ? 'warn' : '';
    $('accDebt').textContent = Number(acc.debt || 0) > 0.005 ? money(acc.debt) : '0.00';
    $('accDebt').className = Number(acc.debt || 0) > 0.005 ? 'warn' : '';
    const margin = acc.margin_ratio;
    $('accMargin').textContent = margin == null ? '—' : Number(margin).toFixed(2) + '%';
    $('accMargin').className = margin == null ? ''
      : (margin < 10 ? 'danger' : (margin < 25 ? 'warn' : ''));
    $('accInterest').textContent = Number(acc.total_interest || 0).toFixed(4);

    const select = $('leverageSelect');
    if (select && document.activeElement !== select) {
      const value = String(lev);
      if (!Array.from(select.options).some((o) => o.value === value)) {
        const opt = document.createElement('option');
        opt.value = value;
        opt.textContent = value + 'x';
        select.appendChild(opt);
      }
      select.value = value;
    }
    $('leverageHint').textContent =
      `可买额度约 ${money(acc.buying_power)} USDT · 利息 `
      + (Number(acc.borrow_rate_daily || 0) * 100).toFixed(3) + '%/天 · 维持保证金率 '
      + (Number(acc.maintenance_ratio || 0) * 100).toFixed(2).replace(/\.?0+$/, '') + '%';
    $('formNote').textContent =
      `手续费：吃单 0.08% · 挂单 0.04%，单笔最小 10 USDT · 当前 ${lev}x`
      + `（可买约 ${money(acc.buying_power)} USDT）`;
  }

  async function applyLeverage() {
    const select = $('leverageSelect');
    const value = Number(select.value);
    if (!Number.isFinite(value) || value < 1) return toast('请选择杠杆倍数', 'warn');
    $('btnLeverage').disabled = true;
    try {
      const res = await api('/api/account/leverage', {
        method: 'POST', body: { leverage: value },
      });
      toast(`杠杆已调整为 ${res.leverage}x`);
      await refreshAll(false);
    } catch (err) {
      toast(err.message, 'error');
      // 失败时把下拉框拨回账户真实值
      if (S.account) select.value = String(Number(S.account.leverage || 1));
    } finally {
      $('btnLeverage').disabled = false;
    }
  }

  // ============================================================ 渲染：市场情绪
  function renderSentiment() {
    const s = S.sentiment;
    if (!s) return;
    const ad = s.advance_decline || {};
    const ls = s.long_short || {};
    const fg = s.fear_greed || {};
    const up = Number(ad.up || 0);
    const down = Number(ad.down || 0);
    const flat = Number(ad.flat || 0);
    $('sentBreadth').innerHTML =
      `<span class="up">${up}↑</span> <span class="down">${down}↓</span>` +
      (flat ? ` <span class="flat">${flat}→</span>` : '');
    const breadthBar = $('sentBreadthBar');
    breadthBar.style.width = Math.max(0, Math.min(100, Number(ad.up_ratio || 0))) + '%';
    breadthBar.className = up >= down ? 'up' : 'down';

    if (ls.ratio != null) {
      $('sentRatio').textContent = Number(ls.ratio).toFixed(2) + ' : 1';
      $('sentRatioSub').textContent =
        `多头 ${Number(ls.long_pct || 0).toFixed(1)}% · 空头 ${Number(ls.short_pct || 0).toFixed(1)}%`;
    } else if (Number(ls.long_value || 0) > 0) {
      $('sentRatio').textContent = '仅多头';
      $('sentRatioSub').textContent = `多头 ${Number(ls.long_pct || 0).toFixed(1)}% · 空头 0%`;
    } else if (Number(ls.short_value || 0) > 0) {
      $('sentRatio').textContent = '仅空头';
      $('sentRatioSub').textContent = `多头 0% · 空头 ${Number(ls.short_pct || 0).toFixed(1)}%`;
    } else {
      $('sentRatio').textContent = '—';
      $('sentRatioSub').textContent = '全站暂无持仓';
    }
    $('sentLongBar').style.width = Number(ls.long_pct || 0) + '%';
    $('sentShortBar').style.width = Number(ls.short_pct || 0) + '%';

    const idx = Number(fg.index != null ? fg.index : 0);
    const zone = idx >= 56 ? 'greed' : (idx <= 44 ? 'fear' : 'neutral');
    const fgEl = $('sentFg');
    fgEl.textContent = `${idx} · ${fg.label || '—'}`;
    fgEl.className = 'sent-fg ' + zone;
    const fgBar = $('sentFgBar');
    fgBar.style.width = Math.max(0, Math.min(100, idx)) + '%';
    fgBar.className = zone;
    $('sentHint').textContent = '更新 ' + String(s.updated_at || '').slice(11);
  }

  function renderPositions() {
    const box = $('pane-positions');
    const rows = (S.account && S.account.positions) || [];
    if (!rows.length) {
      box.innerHTML = '<div class="empty">还没有持仓<br>在右侧下单后，这里会显示持仓和浮动盈亏</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>交易对</th><th>方向</th><th class="num">数量</th><th class="num">可用</th>
          <th class="num">成本价</th><th class="num">现价</th><th class="num">市值</th>
          <th class="num">浮动盈亏</th><th class="num">收益率</th>
        </tr></thead>
        <tbody>
        ${rows.map((p) => `
          <tr>
            <td class="mono">${esc(p.symbol)}</td>
            <td><span class="dir-tag ${p.direction === 'short' ? 'short' : 'long'}">${p.direction === 'short' ? '做空' : '做多'}</span></td>
            <td class="num">${qtyText(Math.abs(p.qty))}</td>
            <td class="num muted">${qtyText(p.available_qty)}</td>
            <td class="num">${priceText(p.avg_cost)}</td>
            <td class="num">${priceText(p.last)}</td>
            <td class="num">${money(p.market_value)}</td>
            <td class="num ${pnlClass(p.pnl)}">${money(p.pnl)}</td>
            <td class="num ${pnlClass(p.pnl_pct)}">${pct(p.pnl_pct)}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  // 开多 / 平多 / 开空 / 平空 的中文说法
  function actionText(side, direction) {
    if (direction === 'short') return side === 'sell' ? '开空' : '平空';
    return side === 'buy' ? '开多' : '平多';
  }

  const STATUS_TEXT = {
    pending: '挂单中', partial: '部分成交', filled: '已成交',
    cancelled: '已撤', rejected: '已拒绝',
  };

  function renderOrders() {
    const box = $('pane-orders');
    if (!S.orders.length) {
      box.innerHTML = '<div class="empty">还没有委托</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>时间</th><th>交易对</th><th>方向</th><th>类型</th>
          <th class="num">价格</th><th class="num">数量</th><th class="num">已成交</th>
          <th>状态</th><th></th>
        </tr></thead>
        <tbody>
        ${S.orders.map((o) => `
          <tr>
            <td class="mono muted">${esc((o.created_at || '').slice(11))}</td>
            <td class="mono">${esc(o.symbol)}</td>
            <td class="${o.side === 'buy' ? 'up' : 'down'}">${actionText(o.side, o.direction)}</td>
            <td class="muted">${o.type === 'market' ? '市价' : '限价'}</td>
            <td class="num">${priceText(o.price)}</td>
            <td class="num">${qtyText(o.qty)}</td>
            <td class="num">${qtyText(o.filled_qty)}</td>
            <td>${STATUS_TEXT[o.status] || o.status}
              ${o.reject_reason ? `<span class="muted">· ${esc(o.reject_reason)}</span>` : ''}</td>
            <td>${(o.status === 'pending' || o.status === 'partial')
              ? `<button class="row-btn danger" data-cancel="${o.id}">撤单</button>` : '—'}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;

    box.querySelectorAll('[data-cancel]').forEach((btn) => {
      btn.addEventListener('click', () => cancelOrder(Number(btn.dataset.cancel)));
    });
  }

  function renderTrades() {
    const box = $('pane-trades');
    if (!S.trades.length) {
      box.innerHTML = '<div class="empty">还没有成交</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>时间</th><th>交易对</th><th>方向</th><th class="num">价格</th>
          <th class="num">数量</th><th class="num">金额</th><th class="num">手续费</th><th>类型</th>
        </tr></thead>
        <tbody>
        ${S.trades.map((t) => `
          <tr>
            <td class="mono muted">${esc((t.created_at || '').slice(11))}</td>
            <td class="mono">${esc(t.symbol)}</td>
            <td class="${t.side === 'buy' ? 'up' : 'down'}">${actionText(t.side, t.direction)}</td>
            <td class="num">${priceText(t.price)}</td>
            <td class="num">${qtyText(t.qty)}</td>
            <td class="num">${money(t.amount)}</td>
            <td class="num muted">${Number(t.fee).toFixed(4)}</td>
            <td class="muted">${t.liquidity === 'maker' ? '挂单' : '吃单'}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  function renderClock() {
    const clock = S.clock;
    if (!clock) return;
    const pill = $('clockPill');
    pill.classList.toggle('accelerated', !!clock.accelerated);
    $('clockText').textContent = clock.speed_label || '实时';
    $('clockTime').textContent = clock.virtual_time || '—';
  }

  // ============================================================ 下单
  function updateAmount() {
    const price = Number($('orderPrice').value) || (S.quotes[S.symbol] || {}).last || 0;
    const qty = Number($('orderQty').value) || 0;
    $('orderAmount').textContent = price && qty ? money(price * qty) : '—';
  }

  function updateSubmitLabel() {
    const submit = $('orderSubmit');
    submit.className = 'submit' + (S.side === 'sell' ? ' sell' : '');
    const act = S.direction === 'short'
      ? (S.side === 'sell' ? '卖出开空' : '买入平空')
      : (S.side === 'buy' ? '买入开多' : '卖出平多');
    submit.textContent = `${act} ${S.symbol.split('/')[0]}`;
  }

  function setSide(side) {
    S.side = side;
    document.querySelectorAll('#sideSwitch button').forEach((btn) => {
      btn.className = btn.dataset.side === side
        ? (side === 'buy' ? 'active-buy' : 'active-sell') : '';
    });
    updateSubmitLabel();
  }

  function setDirection(dir) {
    S.direction = dir === 'short' ? 'short' : 'long';
    document.querySelectorAll('#dirSwitch button').forEach((btn) => {
      btn.className = btn.dataset.dir === S.direction
        ? (S.direction === 'long' ? 'active-long' : 'active-short') : '';
    });
    // 切到做空时默认「卖出=开空」，切回做多时默认「买入=开多」
    setSide(S.direction === 'short' ? 'sell' : 'buy');
  }

  function fillPercent(ratio) {
    const price = Number($('orderPrice').value) || (S.quotes[S.symbol] || {}).last || 0;
    if (!price || !S.account) return;
    const acc = S.account;
    const maxOrder = Number(acc.max_order_notional || Infinity);
    const findPos = (long) => (acc.positions || []).find(
      (p) => p.symbol === S.symbol && (long ? p.qty > 0 : p.qty < 0));
    if (S.direction === 'long' && S.side === 'buy') {
      // 买入开多：可用现金 × 杠杆，受单笔最大名义金额限制
      const leverage = Number(acc.leverage || 1);
      const budget = Math.min(acc.cash * leverage * ratio, maxOrder);
      $('orderQty').value = Number((budget / price * 0.998).toFixed(6));
    } else if (S.direction === 'long' && S.side === 'sell') {
      const pos = findPos(true);
      $('orderQty').value = Number(((pos ? pos.available_qty : 0) * ratio).toFixed(8));
    } else if (S.direction === 'short' && S.side === 'sell') {
      // 卖出开空：按「可用保证金 × 杠杆」算可开名义，受单笔上限限制
      const budget = Math.min(Number(acc.buying_power || 0) * ratio, maxOrder);
      $('orderQty').value = Number((budget / price * 0.998).toFixed(6));
    } else {
      const pos = findPos(false);
      $('orderQty').value = Number(((pos ? pos.available_qty : 0) * ratio).toFixed(8));
    }
    updateAmount();
  }

  async function submitOrder(ev) {
    ev.preventDefault();
    if (S.busy) return;
    const type = $('orderType').value;
    const price = Number($('orderPrice').value) || 0;
    const qty = Number($('orderQty').value) || 0;
    if (qty <= 0) return toast('请填写数量', 'warn');
    if (type === 'limit' && price <= 0) return toast('限价单请填写价格', 'warn');

    S.busy = true;
    $('orderSubmit').disabled = true;
    try {
      const res = await api('/api/orders', {
        method: 'POST',
        body: { symbol: S.symbol, side: S.side, direction: S.direction, type, price, qty },
      });
      const o = res.order || {};
      const status = STATUS_TEXT[o.status] || o.status;
      if (o.status === 'filled') {
        toast(`已成交：${qtyText(o.filled_qty)} @ ${priceText(o.avg_fill_price)}`);
      } else if (o.status === 'partial') {
        toast(`部分成交 ${qtyText(o.filled_qty)}，剩余挂单`, 'warn');
      } else if (o.status === 'pending') {
        toast('已挂单，等待价格回来成交');
      } else {
        toast(`${status}：${o.reject_reason || ''}`, 'warn');
      }
      $('orderQty').value = '';
      updateAmount();
      await refreshAll(false);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      S.busy = false;
      $('orderSubmit').disabled = false;
    }
  }

  async function cancelOrder(id) {
    try {
      const res = await api('/api/orders/cancel', { method: 'POST', body: { id } });
      toast(`已撤单，释放 ${qtyText(res.cancelled_qty)}`);
      await refreshAll(false);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================ 登录
  function openLogin(message) {
    $('loginModal').classList.remove('hidden');
    $('loginError').classList.toggle('hidden', !message);
    $('loginError').textContent = message || '';
  }

  async function doLogin() {
    const username = $('loginUser').value.trim();
    const password = $('loginPass').value;
    try {
      const res = await api('/api/auth/login', {
        method: 'POST', body: { username, password },
      });
      setSession(res);
      await boot();
      toast('登录成功');
    } catch (err) {
      $('loginError').classList.remove('hidden');
      $('loginError').textContent = err.message;
    }
  }

  async function doRegister() {
    const username = $('loginUser').value.trim();
    const password = $('loginPass').value;
    try {
      const res = await api('/api/auth/register', {
        method: 'POST',
        body: { username, password, display_name: username },
      });
      setSession(res);
      await boot();
      toast('开户成功，已赠送 100,000 USDT 模拟资金');
    } catch (err) {
      $('loginError').classList.remove('hidden');
      $('loginError').textContent = err.message;
    }
  }

  // ============================================================ 事件
  function switchTab(name) {
    S.tab = name;
    document.querySelectorAll('.tab').forEach((el) => {
      el.classList.toggle('active', el.dataset.tab === name);
    });
    document.querySelectorAll('.tab-pane').forEach((el) => {
      el.classList.toggle('active', el.id === 'pane-' + name);
    });
    renderChart();
  }

  function bindEvents() {
    $('orderForm').addEventListener('submit', submitOrder);
    document.querySelectorAll('#dirSwitch button').forEach((btn) => {
      btn.addEventListener('click', () => setDirection(btn.dataset.dir));
    });
    document.querySelectorAll('#sideSwitch button').forEach((btn) => {
      btn.addEventListener('click', () => setSide(btn.dataset.side));
    });
    $('orderPrice').addEventListener('input', updateAmount);
    $('orderQty').addEventListener('input', updateAmount);
    $('btnLeverage').addEventListener('click', applyLeverage);
    $('leverageSelect').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') applyLeverage();
    });
    $('orderType').addEventListener('change', () => {
      const market = $('orderType').value === 'market';
      $('orderPrice').disabled = market;
      if (market) $('orderPrice').value = (S.quotes[S.symbol] || {}).last || '';
    });
    document.querySelectorAll('[data-pct]').forEach((btn) => {
      btn.addEventListener('click', () => fillPercent(Number(btn.dataset.pct)));
    });

    document.querySelectorAll('.tab').forEach((el) => {
      el.addEventListener('click', () => switchTab(el.dataset.tab));
    });

    let searchTimer = null;
    $('marketSearch').addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        S.search = e.target.value;
        renderMarket();
      }, 120);
    });

    $('btnLogin').addEventListener('click', doLogin);
    $('btnRegister').addEventListener('click', doRegister);
    $('loginPass').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') doLogin();
    });
    $('btnSwitchUser').addEventListener('click', () => {
      openLogin('');
      $('loginUser').value = '';
      $('loginPass').value = '';
    });
    // 「管理」跳到独立控制台页面（调试台 + 用户与资金）
    $('btnAdmin').addEventListener('click', () => { location.href = '/admin'; });

    window.addEventListener('resize', () => renderChart());
  }

  document.addEventListener('DOMContentLoaded', init);
})();
