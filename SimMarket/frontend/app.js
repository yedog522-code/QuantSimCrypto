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
    tab: 'positions',
    clock: null,
    search: '',
    timer: null,
    adminStats: null,
    adminUsers: [],
    busy: false,
  };

  const $ = (id) => document.getElementById(id);

  // 调试台的本地状态：只放这一页的操作记录与最近一次后端快照
  const DBG = { data: null, snaps: [], log: [], bound: false };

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
    $('btnAdmin').classList.toggle('hidden', !isAdmin);
    $('tabAdmin').classList.toggle('hidden', !isAdmin);
    $('tabDebug').classList.toggle('hidden', !isAdmin);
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
      const [quotes, account, orders, trades, clock] = await Promise.all([
        api('/api/market/quotes'),
        api('/api/account'),
        api('/api/orders?limit=40'),
        api('/api/trades?limit=40'),
        api('/api/market/clock'),
      ]);
      S.quotes = {};
      (quotes.items || []).forEach((q) => { S.quotes[q.symbol] = q; });
      S.account = account;
      S.orders = orders.items || [];
      S.trades = trades.items || [];
      S.clock = clock;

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
      renderPositions();
      renderOrders();
      renderTrades();
      renderClock();
      if (S.user && S.user.role === 'admin' && S.tab === 'admin') loadAdmin(true);
      if (S.user && S.user.role === 'admin' && S.tab === 'debug') loadDebug(true);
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
    $('accPnl').textContent = (acc.total_pnl >= 0 ? '+' : '') + money(acc.total_pnl);
    $('accPnl').className = pnlClass(acc.total_pnl);
    $('accFee').textContent = money(acc.total_fee);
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
          <th>交易对</th><th class="num">数量</th><th class="num">可用</th>
          <th class="num">成本价</th><th class="num">现价</th><th class="num">市值</th>
          <th class="num">浮动盈亏</th><th class="num">收益率</th>
        </tr></thead>
        <tbody>
        ${rows.map((p) => `
          <tr>
            <td class="mono">${esc(p.symbol)}</td>
            <td class="num">${qtyText(p.qty)}</td>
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
            <td class="${o.side === 'buy' ? 'up' : 'down'}">${o.side === 'buy' ? '买入' : '卖出'}</td>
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
            <td class="${t.side === 'buy' ? 'up' : 'down'}">${t.side === 'buy' ? '买入' : '卖出'}</td>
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

  function setSide(side) {
    S.side = side;
    document.querySelectorAll('#sideSwitch button').forEach((btn) => {
      btn.className = btn.dataset.side === side
        ? (side === 'buy' ? 'active-buy' : 'active-sell') : '';
    });
    const submit = $('orderSubmit');
    submit.className = 'submit' + (side === 'sell' ? ' sell' : '');
    submit.textContent = (side === 'buy' ? '买入 ' : '卖出 ') +
      S.symbol.split('/')[0];
  }

  function fillPercent(ratio) {
    const price = Number($('orderPrice').value) || (S.quotes[S.symbol] || {}).last || 0;
    if (!price || !S.account) return;
    if (S.side === 'buy') {
      const budget = S.account.cash * ratio;
      const qty = budget / price * 0.998;
      $('orderQty').value = Number(qty.toFixed(6));
    } else {
      const pos = (S.account.positions || []).find((p) => p.symbol === S.symbol);
      const qty = (pos ? pos.available_qty : 0) * ratio;
      $('orderQty').value = Number(qty.toFixed(8));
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
        body: { symbol: S.symbol, side: S.side, type, price, qty },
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

  // ============================================================ 管理
  async function loadAdmin(silent) {
    try {
      const [stats, users] = await Promise.all([
        api('/api/admin/stats'),
        api('/api/admin/users'),
      ]);
      S.adminStats = stats;
      S.adminUsers = users.items || [];
      renderAdmin();
    } catch (err) {
      if (!silent) toast(err.message, 'error');
    }
  }

  function renderAdmin() {
    const box = $('pane-admin');
    const stats = S.adminStats || {};
    const clock = S.clock || {};
    const presets = clock.presets || [];

    box.innerHTML = `
      <div class="admin-box">
        <div class="admin-section">
          <h3>交易所时间</h3>
          <div class="admin-body">
            <div class="admin-row">
              ${presets.map((p) => `
                <button class="preset${Number(p.value) === Number(clock.step_minutes || 0) ? ' active' : ''}"
                        data-speed="${Number(p.value)}">${esc(p.label)}</button>`).join('')}
            </div>
            <div class="admin-row">
              <input type="number" id="adminMinutes" value="${clock.step_minutes || 60}" min="0" max="1440" step="5">
              <button class="mini-btn" id="btnApplySpeed">应用（分钟/tick）</button>
              <button class="mini-btn" id="btnResetSpeed">回到实时</button>
            </div>
            <div class="param-help">当前虚拟时间：${esc(clock.virtual_time || '—')}，
              每个 tick 前进 ${clock.step_minutes || 0} 分钟。</div>
          </div>
        </div>

        <div class="admin-section">
          <h3>全局统计</h3>
          <div class="admin-stats">
            <div class="stat"><span>用户</span><b>${stats.users || 0}</b></div>
            <div class="stat"><span>委托</span><b>${stats.orders || 0}</b></div>
            <div class="stat"><span>挂单中</span><b>${stats.open_orders || 0}</b></div>
            <div class="stat"><span>成交</span><b>${stats.trades || 0}</b></div>
            <div class="stat"><span>成交额</span><b>${money(stats.turnover || 0)}</b></div>
            <div class="stat"><span>手续费</span><b>${money(stats.fee || 0)}</b></div>
          </div>
        </div>

        <div class="admin-section">
          <h3>用户与资金</h3>
          <table>
            <thead><tr><th>用户</th><th>角色</th><th class="num">可用</th>
            <th class="num">冻结</th><th></th></tr></thead>
            <tbody>
              ${S.adminUsers.map((u) => `
                <tr>
                  <td>${esc(u.display_name || u.username)}<span class="muted"> · ${esc(u.username)}</span></td>
                  <td class="muted">${u.role === 'admin' ? '管理员' : '交易员'}</td>
                  <td class="num">${money(u.cash)}</td>
                  <td class="num muted">${money(u.frozen_cash)}</td>
                  <td>
                    <button class="row-btn" data-adjust="${u.id}">注资</button>
                    <button class="row-btn danger" data-reset="${u.id}">重置</button>
                  </td>
                </tr>`).join('')}
            </tbody>
          </table>
        </div>
      </div>`;

    box.querySelectorAll('[data-speed]').forEach((btn) => {
      btn.addEventListener('click', () => clockAction(Number(btn.dataset.speed)));
    });
    box.querySelector('#btnApplySpeed').addEventListener('click', () => {
      clockAction(Number(box.querySelector('#adminMinutes').value) || 0);
    });
    box.querySelector('#btnResetSpeed').addEventListener('click', () => {
      api('/api/market/clock', { method: 'POST', body: { action: 'reset' } })
        .then(() => { toast('已回到实时'); refreshAll(false); loadAdmin(true); })
        .catch((err) => toast(err.message, 'error'));
    });
    box.querySelectorAll('[data-adjust]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const amount = Number(prompt('给这个账户加多少 USDT？（负数表示扣减）', '10000'));
        if (!Number.isFinite(amount) || amount === 0) return;
        try {
          await api('/api/admin/adjust', {
            method: 'POST',
            body: { user_id: Number(btn.dataset.adjust), amount, remark: '管理面板注资' },
          });
          toast('资金已调整');
          loadAdmin(true);
        } catch (err) {
          toast(err.message, 'error');
        }
      });
    });
    box.querySelectorAll('[data-reset]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!confirm('重置这个账户？持仓、挂单和盈亏都会清空。')) return;
        try {
          await api('/api/admin/reset', {
            method: 'POST', body: { user_id: Number(btn.dataset.reset) },
          });
          toast('账户已重置');
          loadAdmin(true);
        } catch (err) {
          toast(err.message, 'error');
        }
      });
    });
  }

  async function clockAction(minutes) {
    try {
      const res = await api('/api/market/clock', {
        method: 'POST', body: { action: 'set_speed', minutes },
      });
      toast(minutes > 0 ? `已加速：每个 tick 前进 ${minutes} 分钟` : '已回到实时');
      S.clock = res.status;
      renderClock();
      loadAdmin(true);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================ 调试台
  function dbgStamp() {
    const now = new Date();
    return [now.getHours(), now.getMinutes(), now.getSeconds()]
      .map((n) => String(n).padStart(2, '0')).join(':');
  }

  function dbgLog(text) {
    DBG.log.unshift({ t: dbgStamp(), text });
    if (DBG.log.length > 60) DBG.log.pop();
    renderDbgLog();
  }

  function renderDbgLog() {
    const box = $('dbgLog');
    if (!box) return;
    if (!DBG.log.length) {
      box.innerHTML = '<div class="empty">还没有调试操作</div>';
      return;
    }
    box.innerHTML = DBG.log.map((l) => `
      <div class="log-item">
        <span class="t">${l.t}</span><span class="d">${esc(l.text)}</span>
      </div>`).join('');
  }

  async function loadDebug(silent) {
    try {
      const [status, snaps] = await Promise.all([
        api('/api/admin/debug'),
        api('/api/admin/debug/snapshots?limit=30'),
      ]);
      DBG.data = status;
      DBG.snaps = snaps.items || [];
      renderDebug();
    } catch (err) {
      if (!silent) toast(err.message, 'error');
    }
  }

  function applyDebugStatus(res) {
    if (res && res.status) {
      DBG.data = res.status;
      renderDebug();
    }
  }

  function renderDebug() {
    const d = DBG.data;
    if (!d) return;
    const c = d.clock || {};
    const e = d.engine || {};
    const st = d.settle || {};
    const n = d.counters || {};
    const vt = c.virtual_time || '—';
    const paused = !!e.paused;

    $('dbgStats').innerHTML = [
      ['模拟时间', vt.slice(11), vt.slice(0, 10) + ' · UTC'],
      ['时间偏移', c.offset_text || '0 秒', '真实 ' + (c.real_time || '—').slice(11)],
      ['加速档位', c.accelerated ? (c.speed_ratio + '×') : '实时',
        (c.step_minutes || 0) + ' 分钟 / tick'],
      ['行情状态', paused ? '已暂停' : '运行中',
        'tick ' + (e.ticks || 0) + ' · 间隔 ' + (e.interval || 0) + 's'],
      ['未成交委托', String(n.open_orders || 0), '成交 ' + (n.trades || 0) + ' 笔'],
      ['上次结算', (st.last_period || '未结算').slice(5) || '未结算',
        st.mode === 'manual' ? '手动模式' : ('每 ' + (st.period_hours || 24) + ' 小时自动')],
    ].map(([k, v, s]) => `
      <div class="dbg-stat">
        <span>${esc(k)}</span><b>${esc(v)}</b><i>${esc(s)}</i>
      </div>`).join('');

    const seg = $('dbgSpeedSeg');
    seg.innerHTML = (d.presets || []).map((p) => `
      <button data-act="speed" data-value="${Number(p.value)}"
        class="${Number(p.value) === Number(c.step_minutes || 0) ? 'active' : ''}"
      >${esc(p.label)}</button>`).join('');
    if (document.activeElement !== $('dbgSpeedCustom')) {
      $('dbgSpeedCustom').value = c.step_minutes || 0;
    }

    const pauseBtn = $('dbgPauseBtn');
    pauseBtn.textContent = paused ? '继续播放' : '暂停行情';
    pauseBtn.dataset.value = paused ? '0' : '1';
    pauseBtn.classList.toggle('warn', paused);
    const tag = $('dbgPauseTag');
    tag.textContent = paused ? '已暂停' : '运行中';
    tag.className = 'dbg-tag' + (paused ? ' warn' : '');

    $('dbgSettleMode').querySelectorAll('[data-act]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.value === (st.mode || 'auto'));
    });
    $('dbgSettlePeriod').querySelectorAll('[data-act]').forEach((btn) => {
      btn.classList.toggle('active',
        Number(btn.dataset.value) === Number(st.period_hours || 24));
    });
    $('dbgSettleInfo').textContent =
      `当前周期 ${st.current_period || '—'} · 上次结算 ${st.last_period || '未结算'}` +
      (st.last_at ? `（${st.last_at}）` : '');

    const note = $('dbgEngineNote');
    if (note) {
      note.textContent = e.last_error
        ? ('最近一次错误：' + e.last_error)
        : `已跑 ${e.ticks || 0} 个 tick，没有报错。`;
    }

    renderDbgSnapshots();
  }

  function renderDbgSnapshots() {
    const box = $('dbgSnapshots');
    const rows = DBG.snaps || [];
    $('dbgSnapHint').textContent = rows.length ? `最近 ${rows.length} 条` : '暂无';
    if (!rows.length) {
      box.innerHTML = '<div class="empty">还没有结算记录。点「立即结算」会写入一条。</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>结算周期</th><th>账户</th><th class="num">总资产</th>
          <th class="num">可用</th><th class="num">持仓市值</th><th class="num">周期盈亏</th>
        </tr></thead>
        <tbody>
        ${rows.map((r) => `
          <tr>
            <td class="mono">${esc(r.period)}</td>
            <td>${esc(r.display_name || r.username || ('#' + r.user_id))}</td>
            <td class="num">${money(r.total_asset)}</td>
            <td class="num muted">${money(r.cash)}</td>
            <td class="num">${money(r.market_value)}</td>
            <td class="num ${pnlClass(r.pnl)}">${money(r.pnl)}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  function bindDebug() {
    if (DBG.bound) return;
    DBG.bound = true;
    $('pane-debug').addEventListener('click', async (ev) => {
      const btn = ev.target.closest('[data-act]');
      if (!btn) return;
      const act = btn.dataset.act;
      const value = btn.dataset.value;
      try {
        if (act === 'speed') {
          $('dbgSpeedCustom').value = value;
          await dbgApplySpeed(Number(value));
        } else if (act === 'apply-speed') {
          await dbgApplySpeed(Number($('dbgSpeedCustom').value) || 0);
        } else if (act === 'reset-clock') {
          await dbgResetClock();
        } else if (act === 'pause') {
          await dbgPause(value === '1');
        } else if (act === 'tick-once') {
          await dbgTicks(1);
        } else if (act === 'step') {
          await dbgStep(Number(value));
        } else if (act === 'step-custom') {
          await dbgStep(Number($('dbgStepCustom').value) || 1);
        } else if (act === 'goto') {
          await dbgGoto();
        } else if (act === 'ticks') {
          await dbgTicks(Number($('dbgTickCount').value) || 1);
        } else if (act === 'settle-once') {
          await dbgSettle(1, false);
        } else if (act === 'settle-multi') {
          await dbgSettle(Number($('dbgSettleTimes').value) || 1, true);
        } else if (act === 'settle-mode') {
          await dbgSettleConfig({ mode: value });
        } else if (act === 'settle-period') {
          await dbgSettleConfig({ hours: Number(value) });
        } else if (act === 'clear-log') {
          DBG.log = [];
          renderDbgLog();
        }
      } catch (err) {
        toast(err.message, 'error');
      }
    });
    renderDbgLog();
  }

  async function dbgApplySpeed(minutes) {
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'set_speed', minutes },
    });
    applyDebugStatus(res);
    dbgLog(minutes > 0
      ? `加速档位 → ${res.status.clock.speed_label}（${minutes} 分钟/tick）`
      : '已恢复实时速度');
    toast(minutes > 0 ? `已加速到 ${res.status.clock.speed_label}` : '已恢复实时速度');
  }

  async function dbgResetClock() {
    if (!confirm('回到实时？虚拟时间会重置为真实时间，并关闭加速档位。')) return;
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'reset' },
    });
    applyDebugStatus(res);
    dbgLog('回到实时 → ' + res.status.clock.virtual_time);
    toast('已回到实时时间');
    await refreshAll(false);
  }

  async function dbgPause(paused) {
    const res = await api('/api/admin/debug/pause', {
      method: 'POST', body: { paused: paused ? 1 : 0 },
    });
    applyDebugStatus(res);
    dbgLog(paused ? '行情已暂停（虚拟时间冻结）' : '行情已继续');
    toast(paused ? '已暂停：价格与虚拟时间都停住' : '已继续播放');
  }

  async function dbgStep(minutes) {
    if (!Number.isFinite(minutes) || minutes <= 0) return toast('步进分钟数要大于 0', 'warn');
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'step', minutes },
    });
    applyDebugStatus(res);
    dbgLog(`前进 ${minutes} 分钟 → ${res.status.clock.virtual_time}`
      + (res.settled ? `（补结算 ${res.period}）` : ''));
    toast(`时间已前进 ${minutes} 分钟`);
    await refreshAll(false);
  }

  async function dbgGoto() {
    const at = $('dbgGoto').value.trim();
    if (!at) return toast('请先填写要跳转到的时间（UTC）', 'warn');
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'jump', at },
    });
    applyDebugStatus(res);
    dbgLog(`跳转到 ${at} → ${res.status.clock.virtual_time}`
      + (res.settled ? `（补结算 ${res.period}）` : ''));
    toast('已跳转到 ' + res.status.clock.virtual_time);
    await refreshAll(false);
  }

  async function dbgTicks(count) {
    if (!Number.isFinite(count) || count <= 0) return toast('tick 数量要大于 0', 'warn');
    const res = await api('/api/admin/debug/ticks', {
      method: 'POST', body: { count },
    });
    applyDebugStatus(res);
    dbgLog(`行情快进 ${res.advanced} tick（累计 ${res.ticks}）`);
    toast(`已快进 ${res.advanced} 个 tick`);
    await refreshAll(false);
  }

  async function dbgSettle(times, advance) {
    if (advance && !confirm(`将连续跨过 ${times} 个结算周期并各写一次快照，继续？`)) return;
    const res = await api('/api/admin/debug/settle', {
      method: 'POST', body: { times, advance: advance ? 1 : 0 },
    });
    applyDebugStatus(res);
    const periods = res.periods || [];
    dbgLog(advance
      ? `连过 ${periods.length} 个周期 → ${periods[periods.length - 1] || '—'}`
      : `立即结算 ${periods[0] || '—'}`);
    toast(advance ? `已结算 ${periods.length} 个周期` : '已写入本期快照');
    await loadDebug(true);
  }

  async function dbgSettleConfig(payload) {
    const res = await api('/api/admin/debug/settle-config', {
      method: 'POST', body: payload,
    });
    applyDebugStatus(res);
    const st = res.status.settle;
    dbgLog(`结算设置 → ${st.mode === 'manual' ? '手动' : '自动'} / ${st.period_hours}h`);
    toast(st.mode === 'manual' ? '已切换为手动结算' : `已切换为每 ${st.period_hours} 小时自动结算`);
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
    // 调试台内容多，打开时把 K 线图让出空间
    const center = document.querySelector('.center');
    if (center) center.classList.toggle('dbg-mode', name === 'debug');
    if (name === 'admin') loadAdmin(false);
    if (name === 'debug') loadDebug(false);
    if (name !== 'debug') renderChart();
  }

  function bindEvents() {
    $('orderForm').addEventListener('submit', submitOrder);
    bindDebug();
    document.querySelectorAll('#sideSwitch button').forEach((btn) => {
      btn.addEventListener('click', () => setSide(btn.dataset.side));
    });
    $('orderPrice').addEventListener('input', updateAmount);
    $('orderQty').addEventListener('input', updateAmount);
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
    $('btnAdmin').addEventListener('click', () => switchTab('admin'));

    window.addEventListener('resize', () => renderChart());
  }

  document.addEventListener('DOMContentLoaded', init);
})();
