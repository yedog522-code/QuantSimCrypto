/* ============================================================
   QuantCrypto 前端逻辑
   纯原生 JS，无框架、无 CDN，离线可用。
   ============================================================ */

(function () {
  'use strict';

  // ============================================================ 全局状态
  const S = {
    mode: 'auto',            // auto | semi | backtest
    strategies: [],
    strategyKey: '',
    params: {},
    universe: [],
    selected: new Set(),
    running: false,
    paused: false,
    pollTimer: null,
    lastState: null,
    btResult: null,
    tab: 'scan',
    chartMode: 'equity',     // equity | drawdown | kline
    bookSymbol: '',
    book: null,
    klines: [],
    klineSymbol: '',
    orderSide: 'buy',
    orderDirection: 'long',  // long 做多 | short 做空
    sentiment: null,         // 市场情绪快照（涨跌家数 / 多空持仓比 / 恐慌贪婪指数）
    sentTimer: null,
    clockSig: '',
    catalog: { indicators: [], operators: [], max_rules: 8 },
    rules: { entry: [], exit: [] },
    editingKey: '',
    capitalTouched: false,   // 用户是否手动改过「初始资金」输入框
    leverage: 1,             // 当前选择的杠杆倍数
    leverageMax: 100,
    leverageTouched: false,  // 用户是否手动改过杠杆（运行中/恢复时不再覆盖）
    leverageConf: { default: 1, max: 100, borrow_rate_daily: 0.0005, maintenance_ratio: 0.005 },
  };

  const $ = (id) => document.getElementById(id);

  // ============================================================ 工具
  function esc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function num(value, digits) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return n.toFixed(digits == null ? 2 : digits);
  }

  function money(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function compact(value) {
    // 坐标轴刻度用 k / M，不用「万」：中文字体在部分环境里缺字，
    // 而且 USDT 金额用 10.5k 比 1.05 万更符合交易习惯。
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    const abs = Math.abs(n);
    if (abs >= 1e9) return (n / 1e9).toFixed(2) + 'B';
    if (abs >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (abs >= 1e3) return (n / 1e3).toFixed(1) + 'k';
    return n.toFixed(2);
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

  // 开多 / 平多 / 开空 / 平空 的统一说法
  function actionText(side, direction) {
    if (direction === 'short') return side === 'sell' ? '开空' : '平空';
    if (side === 'short') return '开空';
    if (side === 'cover') return '平空';
    return side === 'buy' ? '开多' : '平多';
  }

  function clock(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    const p = (x) => String(x).padStart(2, '0');
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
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
    }, 3400);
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
    if (!resp.ok || (data && data.ok === false)) {
      const msg = (data && data.error && data.error.message) || ('请求失败（' + resp.status + '）');
      throw new Error(msg);
    }
    return data;
  }

  // ============================================================ 初始化
  async function init() {
    bindEvents();
    try {
      const [stg, uni, st, cat] = await Promise.all([
        api('/api/strategies'),
        api('/api/universe'),
        api('/api/state'),
        api('/api/strategies/catalog'),
      ]);
      S.strategies = stg.items || [];
      S.universe = uni.items || [];
      S.catalog = cat;
      if (st.leverage_config) {
        S.leverageConf = st.leverage_config;
        S.leverageMax = Number(st.leverage_config.max || 100);
        S.leverage = Math.min(S.leverageMax,
          Math.max(1, Number(st.leverage_config.default || 1)));
      }
      if (S.strategies.length) selectStrategy(S.strategies[0].key);
      renderUniverse();
      renderLeverage();
      applyState(st);
      drawChart();
      loadClock();
      loadSentiment();
      if (S.sentTimer) clearInterval(S.sentTimer);
      S.sentTimer = setInterval(loadSentiment, 4000);

      if (S.universe.length) {
        renderBookSelect();
        selectBookSymbol(S.universe[0].symbol);
      }
      // 回测演示：?demo=backtest
      // 优先展示服务端最近一次回测结果（刷新页面也能看到），没有才现跑一次
      const demo = new URLSearchParams(location.search).get('demo');
      if (demo === 'backtest') {
        setMode('backtest');
        try {
          const latest = await api('/api/backtest/latest');
          if (latest.result && latest.result.ok) {
            renderBacktest(latest.result);
          } else {
            await handleStart();
          }
        } catch (err) {
          toast('回测演示失败：' + err.message, 'error');
        }
      }

      // 分享用的视图参数：?chart=kline&tab=metrics
      const params = new URLSearchParams(location.search);
      const chartParam = params.get('chart');
      if (chartParam === 'kline' || chartParam === 'drawdown' || chartParam === 'equity') {
        S.chartMode = chartParam;
        if (chartParam === 'kline') await loadKlines();
        drawChart();
      }
      const tabParam = params.get('tab');
      if (tabParam) switchTab(tabParam);
      if (params.get('editor')) openStrategyModal('');
    } catch (err) {
      toast('初始化失败：' + err.message, 'error');
    }
  }

  // ============================================================ 策略
  function selectStrategy(key) {
    S.strategyKey = key;
    const item = S.strategies.find((s) => s.key === key);
    if (!item) return;
    S.params = {};
    (item.params_schema || []).forEach((p) => { S.params[p.key] = p.default; });
    renderStrategies();
    renderParams();
    renderStrategyDesc(item);
  }

  function renderStrategies() {
    const box = $('strategyList');
    box.innerHTML = S.strategies.map((s) => `
      <button class="strategy-item${s.key === S.strategyKey ? ' active' : ''}" data-key="${esc(s.key)}">
        <strong>${esc(s.name)}</strong>
        <span>${esc(s.tagline || '')}</span>
        ${s.custom ? '<span class="tag-custom">自定义</span>' : ''}
      </button>`).join('');
    box.querySelectorAll('.strategy-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (S.running) return toast('运行中不能切换策略，请先停止', 'warn');
        selectStrategy(btn.dataset.key);
      });
    });
    const current = S.strategies.find((s) => s.key === S.strategyKey);
    $('strategyHint').textContent = current && current.custom ? '我的策略' : '内置';
    $('btnEditStrategy').disabled = !(current && current.custom);
  }

  function renderStrategyDesc(item) {
    const box = $('strategyDesc');
    if (!item || !item.description) {
      box.classList.remove('show');
      return;
    }
    // 默认收起：侧栏还要塞下参数、币种池和市场时间，全展开会挤到看不见
    box.textContent = item.description;
  }

  function renderParams() {
    const item = S.strategies.find((s) => s.key === S.strategyKey);
    const box = $('paramList');
    if (!item || !(item.params_schema || []).length) {
      box.innerHTML = '<div class="param-help">这个策略没有可调参数，规则写在策略定义里。</div>';
      return;
    }
    box.innerHTML = item.params_schema.map((p) => {
      const value = S.params[p.key];
      if (p.type === 'bool') {
        return `
          <label class="param-check">
            <input type="checkbox" data-key="${esc(p.key)}" ${value ? 'checked' : ''}>
            <span>
              <b>${esc(p.label)}</b>
              ${p.help ? `<span class="param-help">${esc(p.help)}</span>` : ''}
            </span>
          </label>`;
      }
      const isInt = p.type === 'int';
      const step = p.step != null ? p.step : (isInt ? 1 : 0.1);
      return `
        <div class="param-row">
          <div class="param-head">
            <span>${esc(p.label)}</span>
            <b data-value="${esc(p.key)}">${isInt ? value : num(value, 1)}</b>
          </div>
          <input type="range" data-key="${esc(p.key)}" data-type="${esc(p.type)}"
                 min="${p.min}" max="${p.max}" step="${step}" value="${value}">
          ${p.help ? `<div class="param-help">${esc(p.help)}</div>` : ''}
        </div>`;
    }).join('');

    box.querySelectorAll('input[type=range]').forEach((input) => {
      input.addEventListener('input', () => {
        const key = input.dataset.key;
        const isInt = input.dataset.type === 'int';
        const value = isInt ? parseInt(input.value, 10) : parseFloat(input.value);
        S.params[key] = value;
        const label = box.querySelector(`b[data-value="${key}"]`);
        if (label) label.textContent = isInt ? value : num(value, 1);
      });
    });
    box.querySelectorAll('input[type=checkbox]').forEach((input) => {
      input.addEventListener('change', () => {
        S.params[input.dataset.key] = input.checked;
      });
    });
  }

  // ============================================================ 币种池
  function renderUniverse(filter) {
    const keyword = (filter || '').trim().toLowerCase();
    const list = S.universe.filter((it) => {
      if (!keyword) return true;
      return it.symbol.toLowerCase().includes(keyword) ||
        (it.name || '').toLowerCase().includes(keyword);
    });

    const box = $('universeList');
    if (!list.length) {
      box.innerHTML = '<div class="empty-hint">没有匹配的币种</div>';
      return;
    }
    box.innerHTML = list.map((it) => `
      <label class="universe-row${S.selected.has(it.symbol) ? ' checked' : ''}">
        <input type="checkbox" data-symbol="${esc(it.symbol)}" ${S.selected.has(it.symbol) ? 'checked' : ''}>
        <span class="u-code">${esc(it.base || it.symbol)}</span>
        <span class="u-name">${esc(it.name)}</span>
        <span class="u-chg ${pnlClass(it.change_pct)}">${pct(it.change_pct)}</span>
      </label>`).join('');

    box.querySelectorAll('input[type=checkbox]').forEach((cb) => {
      cb.addEventListener('change', () => {
        if (cb.checked) S.selected.add(cb.dataset.symbol);
        else S.selected.delete(cb.dataset.symbol);
        cb.closest('.universe-row').classList.toggle('checked', cb.checked);
        updateUniverseHint();
      });
    });
    updateUniverseHint();
  }

  function updateUniverseHint() {
    const hint = $('universeHint');
    if (S.mode === 'auto') {
      hint.textContent = S.selected.size ? `已选 ${S.selected.size} 个` : '留空 = 全市场';
    } else {
      hint.textContent = `已选 ${S.selected.size} 个`;
    }
  }

  // ============================================================ 杠杆
  function renderLeverage() {
    const max = S.leverageMax || 100;
    document.querySelectorAll('#leveragePick .lev-btn').forEach((btn) => {
      const lev = Number(btn.dataset.lev);
      btn.classList.toggle('hidden', lev > max);
      btn.classList.toggle('active', lev === S.leverage);
      btn.disabled = !!S.running;
    });
    const hint = $('leverageHint');
    const conf = S.leverageConf || {};
    if (S.leverage <= 1) {
      hint.textContent = '1x · 不加杠杆';
    } else {
      const rate = Number(conf.borrow_rate_daily || 0) * 100;
      hint.textContent = `${S.leverage}x · 借款日息 ${rate.toFixed(3)}%`;
    }
  }

  function setLeverage(value, silent) {
    const max = S.leverageMax || 100;
    const lev = Math.max(1, Math.min(max, Number(value) || 1));
    S.leverage = lev;
    renderLeverage();
    if (!silent && lev > 1) {
      toast(`已选择 ${lev}x 杠杆：借款按日计息，亏损同样放大`, 'warn');
    }
  }

  // ============================================================ 模式
  function setMode(mode) {
    if (S.running) return toast('运行中不能切换模式，请先停止', 'warn');
    S.mode = mode;
    document.querySelectorAll('.mode-item').forEach((el) => {
      el.classList.toggle('active', el.dataset.mode === mode);
    });
    $('btnStart').textContent = mode === 'backtest' ? '开始回测' : '开始运行';
    updateUniverseHint();
    if (mode === 'backtest') {
      S.chartMode = 'equity';
      renderChartTabs();
    }
  }

  // ============================================================ 状态渲染
  function applyState(st) {
    if (!st) return;
    S.lastState = st;
    S.running = !!st.running;
    S.paused = !!st.paused;

    // 账户（或交易所）上的杠杆是真实生效值：没被用户手动改过时同步到选择器
    const accLev = Number((st.account && st.account.leverage) || 1);
    if (st.account && (st.running || st.restored || st.account_source === 'exchange')
        && !S.leverageTouched && accLev >= 1 && accLev !== S.leverage) {
      setLeverage(accLev, true);
    }
    renderLeverage();

    const dot = $('statusDot');
    dot.className = 'dot' + (st.running ? (st.paused ? ' paused' : ' running') : '');
    $('statusText').textContent = st.running ? (st.paused ? '已暂停' : '运行中') : '未运行';
    $('pillMode').textContent = st.mode === 'semi' ? '半自动' : '全自动';
    $('pillStrategy').textContent = st.strategy ? st.strategy.name : '—';

    if (st.running && st.mode && st.mode !== S.mode) {
      S.mode = st.mode;
      document.querySelectorAll('.mode-item').forEach((el) => {
        el.classList.toggle('active', el.dataset.mode === st.mode);
      });
      updateUniverseHint();
    }
    $('metaSource').textContent = '行情源：' + ((st.data_source && st.data_source.label) || '—');
    $('metaBroker').textContent = '通道：' + ((st.broker && st.broker.label) || '—');
    $('metaTick').textContent = st.tick_count ? ('已跑 ' + st.tick_count + ' 轮') : '—';
    renderClock(st.market_clock);

    $('btnStart').classList.toggle('hidden', st.running);
    $('btnPause').classList.toggle('hidden', !st.running);
    $('btnStop').classList.toggle('hidden', !st.running);
    $('btnPause').textContent = st.paused ? '恢复' : '暂停';
    $('btnStart').disabled = false;
    $('orderSubmit').disabled = !st.running;
    $('orderNote').textContent = st.running
      ? '走真实撮合链路：限价单可能只成交一部分，剩余挂在簿子里等价格回来。'
      : '启动会话后才能下单验证撮合（现在可以先看盘口和 K 线）。';

    renderKpis(st);
    renderPending(st.pending || []);
    renderScan(st.scan || []);
    renderPositions((st.account && st.account.positions) || []);
    renderOrders(st);
    renderTrades(st.trade_log || []);
    renderMetrics(st.performance, null);

    if (S.chartMode !== 'kline') {
      drawChart();
    }
  }

  function renderKpis(st) {
    const acc = st.account || {};
    const dayPnl = Number(st.day_pnl || 0);
    const totalPnl = Number(acc.total_pnl || 0);

    $('kpiAsset').textContent = money(acc.total_asset);
    // 接入币交所时，这里的每个数字都是直接读 /api/account 得来的，
    // 和控制台「用户与资金」是同一个接口、同一套公式 —— 标一下，免得用户以为还在看本地账本
    const levNow = Number(acc.leverage || 1);
    $('kpiAssetSub').innerHTML =
      `<span class="${pnlClass(totalPnl)}">累计 ${pct(acc.total_pnl_pct)}</span>` +
      (st.account_source === 'exchange'
        ? ' <span class="state-badge wait" title="与控制台「用户与资金」同源：总资产 = 可用 + 冻结 + 持仓市值 - 负债">已同步币交所</span>'
        : '') +
      (levNow > 1
        ? ` <span class="state-badge wait" title="杠杆倍数：借款按日计息，亏损同样放大">杠杆 ${levNow}x</span>`
        : '');

    $('kpiDayPnl').textContent = (dayPnl >= 0 ? '+' : '') + money(dayPnl);
    $('kpiDayPnl').className = 'kpi-value ' + pnlClass(dayPnl);
    $('kpiDayPnlSub').innerHTML =
      `<span class="${pnlClass(dayPnl)}">${pct(st.day_pnl_pct)}</span>` +
      (st.halted_today ? ' <span class="state-badge wait">今日已熔断</span>' : '');

    $('kpiMarketValue').textContent = money(acc.market_value);
    $('kpiPositions').textContent =
      `持仓 ${acc.position_count || 0} 个 · 成交 ${acc.fill_count || 0} 笔`;

    $('kpiCash').textContent = money(acc.cash);
    const frozen = Number(acc.frozen_cash || 0);
    const debt = Number(acc.debt || 0);
    $('kpiFee').textContent = `累计手续费 ${money(acc.total_fee)}` +
      (frozen > 0.005 ? ` · 挂单冻结 ${money(frozen)}` : '') +
      (debt > 0.005
        ? ` · 负债 ${money(debt)}` +
          (acc.margin_ratio != null ? ` · 保证金率 ${num(acc.margin_ratio, 1)}%` : '')
        : '');

    // 重启后账户是「接上次的」，把本金输入框同步成账户真正的本金。
    // 不同步的话，用户上次用 5 万跑，重启后输入框回到 10 万，
    // 一按开始就变成「换了个新账户」，钱看着又没了。
    // 接入币交所时同理：本金以交易所账户为准。
    const followsAccount = st.restored || st.account_source === 'exchange';
    if (followsAccount && !S.capitalTouched && acc.initial_capital) {
      const input = $('capitalInput');
      if (input && Number(input.value) !== Number(acc.initial_capital)) {
        input.value = String(Math.round(Number(acc.initial_capital)));
      }
    }
  }

  function renderPending(list) {
    const card = $('confirmCard');
    $('pendingCount').textContent = list.length;
    if (!list.length) {
      card.classList.add('hidden');
      return;
    }
    card.classList.remove('hidden');
    $('confirmList').innerHTML = list.map((o) => `
      <div class="confirm-item">
        <div class="confirm-main">
          <div class="confirm-title">
            <span class="side-tag ${o.side}">${actionText(o.side, o.direction)}</span>
            ${esc(o.name || o.symbol)}
            <span class="td-symbol">${esc(o.symbol)}</span>
            <span>${qtyText(o.qty)} 个 @ ${priceText(o.price)}</span>
          </div>
          <div class="confirm-reason">${esc(o.reason)}</div>
        </div>
        <div class="confirm-actions">
          <button class="btn-accept" data-accept="${o.id}">确认下单</button>
          <button class="btn-reject" data-reject="${o.id}">忽略</button>
        </div>
      </div>`).join('');

    $('confirmList').querySelectorAll('[data-accept]').forEach((btn) => {
      btn.addEventListener('click', () => handleConfirm(Number(btn.dataset.accept)));
    });
    $('confirmList').querySelectorAll('[data-reject]').forEach((btn) => {
      btn.addEventListener('click', () => handleReject(Number(btn.dataset.reject)));
    });
  }

  function stateBadgeClass(state) {
    if (!state) return 'wait';
    if (state.indexOf('多头') >= 0 || state.indexOf('突破') >= 0 ||
        state.indexOf('超买') >= 0 || state.indexOf('已站上') >= 0) return 'bull';
    if (state.indexOf('空头') >= 0 || state.indexOf('破位') >= 0 ||
        state.indexOf('超卖') >= 0) return 'bear';
    return 'wait';
  }

  function renderScan(rows) {
    const box = $('pane-scan');
    if (!rows.length) {
      box.innerHTML = '<div class="empty-hint">开始运行后，这里会显示每个币种当前的技术状态<br>让你知道策略在等什么</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>交易对</th><th>名称</th><th class="num">现价</th><th class="num">涨跌</th>
          <th>状态</th><th>说明</th><th>指标</th>
        </tr></thead>
        <tbody>
        ${rows.map((r) => `
          <tr>
            <td class="td-symbol">${esc(r.symbol)}</td>
            <td class="td-name">${esc(r.name)}${r.held ? '<span class="tag-mini">持仓</span>' : ''}</td>
            <td class="num">${priceText(r.price)}</td>
            <td class="num ${pnlClass(r.change_pct)}">${pct(r.change_pct)}</td>
            <td><span class="state-badge ${stateBadgeClass(r.state)}">${esc(r.state)}</span></td>
            <td class="td-reason">${esc(r.detail)}</td>
            <td class="td-reason">${(r.tags || []).map(esc).join(' · ')}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  function renderPositions(rows) {
    const box = $('pane-positions');
    if (!rows.length) {
      box.innerHTML = '<div class="empty-hint">当前没有持仓</div>';
      return;
    }
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>交易对</th><th>名称</th><th>方向</th><th class="num">数量</th><th class="num">成本价</th>
          <th class="num">现价</th><th class="num">市值</th><th class="num">浮动盈亏</th><th class="num">盈亏比例</th>
        </tr></thead>
        <tbody>
        ${rows.map((p) => `
          <tr>
            <td class="td-symbol">${esc(p.symbol)}</td>
            <td class="td-name">${esc(p.name)}</td>
            <td><span class="dir-tag ${p.direction === 'short' || p.qty < 0 ? 'short' : 'long'}">${(p.direction === 'short' || p.qty < 0) ? '做空' : '做多'}</span></td>
            <td class="num">${qtyText(Math.abs(p.qty))}</td>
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
    filled: '已成交', submitted: '挂单中', partial: '部分成交',
    cancelled: '已撤', rejected: '已拒绝', pending: '待确认',
  };

  function renderOrders(st) {
    const box = $('pane-orders');
    const open = st.open_orders || [];
    const history = st.orders || [];
    if (!open.length && !history.length) {
      box.innerHTML = '<div class="empty-hint">还没有委托记录<br>启动会话后，策略或手动下单都会出现在这里</div>';
      return;
    }

    const row = (o, isOpen) => `
      <tr>
        <td class="td-symbol">${clock(o.created_at)}</td>
        <td class="td-symbol">${esc(o.symbol)}</td>
        <td class="${o.side === 'buy' ? 'up' : 'down'}">${actionText(o.side, o.direction)}</td>
        <td>${esc(o.order_type === 'market' ? '市价' : '限价')}</td>
        <td class="num">${qtyText(o.qty)}</td>
        <td class="num">${qtyText(o.filled_qty || 0)}</td>
        <td class="num">${priceText(o.filled_price || o.price)}</td>
        <td class="num">${num(o.fee, 4)}</td>
        <td>${STATUS_TEXT[o.status] || o.status}</td>
        <td class="td-reason">${esc(o.reason)}</td>
        <td>${isOpen ? `<button class="row-action danger" data-cancel="${o.id}">撤单</button>` : '—'}</td>
      </tr>`;

    box.innerHTML = `
      <table>
        <thead><tr>
          <th>时间</th><th>交易对</th><th>方向</th><th>类型</th><th class="num">数量</th>
          <th class="num">已成交</th><th class="num">成交价</th><th class="num">费用</th>
          <th>状态</th><th>原因</th><th></th>
        </tr></thead>
        <tbody>
          ${open.map((o) => row(o, true)).join('')}
          ${history.map((o) => row(o, false)).join('')}
        </tbody>
      </table>`;

    box.querySelectorAll('[data-cancel]').forEach((btn) => {
      btn.addEventListener('click', () => handleCancel(Number(btn.dataset.cancel)));
    });
  }

  function renderTrades(liveTrades) {
    const box = $('pane-trades');
    // 回测模式下展示回测成交；实盘模式下展示实时成交
    const isBacktest = !!(S.btResult && S.btResult.trades && !S.running);
    const list = isBacktest ? S.btResult.trades : (liveTrades || []);

    if (!list.length) {
      box.innerHTML = '<div class="empty-hint">还没有成交记录<br>回测完成或实盘产生成交后，这里会逐笔列出</div>';
      return;
    }

    box.innerHTML = `
      <table>
        <thead><tr>
          <th>${isBacktest ? '日期' : '时间'}</th><th>交易对</th><th>方向</th>
          <th class="num">数量</th><th class="num">价格</th><th class="num">金额</th>
          <th class="num">手续费</th><th class="num">盈亏</th><th>原因</th>
        </tr></thead>
        <tbody>
        ${list.slice().reverse().map((t) => `
          <tr>
            <td class="td-symbol">${esc(t.date || clock(t.ts))}</td>
            <td class="td-symbol">${esc(t.symbol)}</td>
            <td class="${(t.side === 'buy' || t.side === 'cover') ? 'up' : 'down'}">${actionText(t.side, t.direction)}</td>
            <td class="num">${qtyText(t.qty)}</td>
            <td class="num">${priceText(t.price)}</td>
            <td class="num">${money(t.amount)}</td>
            <td class="num">${num(t.fee, 4)}</td>
            <td class="num ${pnlClass(t.pnl)}">${(t.side === 'sell' || t.side === 'cover') ? money(t.pnl) : '—'}</td>
            <td class="td-reason">${esc(t.reason || '')}</td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  function renderMetrics(perf, btMetrics) {
    const box = $('pane-metrics');
    const m = btMetrics || perf;
    if (!m || !m.trading_bars) {
      box.innerHTML = '<div class="empty-hint">还没有绩效数据<br>跑一次回测，或让模拟盘运行一段时间，这里会算出完整的风险收益指标</div>';
      return;
    }
    const items = [
      ['总收益率', pct(m.total_return), pnlClass(m.total_return), `期末 ${money(m.final)}`],
      ['年化收益', pct(m.annual_return), pnlClass(m.annual_return), `${m.trading_bars} 根 K 线折算`],
      ['最大回撤', '-' + num(m.max_drawdown) + '%', 'down', `持续 ${m.max_drawdown_bars || 0} 根`],
      ['夏普比率', num(m.sharpe), m.sharpe >= 1 ? 'up' : 'flat', '每单位波动的超额收益'],
      ['索提诺比率', num(m.sortino), m.sortino >= 1 ? 'up' : 'flat', '只惩罚下跌波动'],
      ['卡玛比率', num(m.calmar), m.calmar >= 1 ? 'up' : 'flat', '年化收益 / 最大回撤'],
      ['年化波动', num(m.volatility) + '%', 'flat', '收益率的年化标准差'],
      ['胜率', num(m.win_rate, 1) + '%', m.win_rate >= 50 ? 'up' : 'flat', `${m.closed_count} 笔已平仓`],
      ['盈亏比', num(m.payoff), m.payoff >= 1.5 ? 'up' : 'flat', `平均赚 ${money(m.avg_win)} / 亏 ${money(m.avg_loss)}`],
      ['利润因子', num(m.profit_factor), m.profit_factor >= 1.5 ? 'up' : 'flat', '总盈利 / 总亏损'],
      ['成交笔数', String(m.trade_count), 'flat', `手续费合计 ${money(m.fee_total)}`],
      ['平均仓位', num(m.avg_exposure) + '%', 'flat', '持仓市值 / 总资产'],
    ];
    if (m.benchmark_return !== undefined) {
      items.push(['基准收益', pct(m.benchmark_return), pnlClass(m.benchmark_return), '等权买入全部币种']);
      items.push(['超额收益', pct(m.excess_return), pnlClass(m.excess_return), '策略 - 基准']);
    }

    box.innerHTML = `
      <div class="metric-grid">
        ${items.map(([label, value, cls, note]) => `
          <div class="metric">
            <span>${esc(label)}</span>
            <strong class="${cls}">${esc(value)}</strong>
            <em>${esc(note)}</em>
          </div>`).join('')}
      </div>
      <div class="metric-note">
        指标口径：年化按 365 天 × 24 小时折算（币圈 7×24 连续交易）；夏普与索提诺以无风险利率 0 计算；
        胜率与盈亏比只统计已平仓的卖出成交。回测与实盘使用同一套计算代码，口径完全一致。
      </div>`;
  }

  function renderLogs(rows) {
    const box = $('pane-logs');
    if (!rows.length) {
      box.innerHTML = '<div class="empty-hint">暂无日志</div>';
      return;
    }
    box.innerHTML = '<div class="log-list">' + rows.slice().reverse().map((l) => `
      <div class="log-row ${esc(l.level)}">
        <span class="log-time">${clock(l.ts)}</span>
        <span class="log-text">${esc(l.text)}</span>
      </div>`).join('') + '</div>';
  }

  // ============================================================ 图表
  function cssVar(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }
  function withAlpha(hex, alpha) {
    const h = String(hex).replace('#', '');
    const full = h.length === 3 ? h.split('').map((c) => c + c).join('') : h;
    const n = parseInt(full, 16);
    if (Number.isNaN(n)) return hex;
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
  }

  function renderChartTabs() {
    document.querySelectorAll('.chart-tab').forEach((el) => {
      el.classList.toggle('active', el.dataset.chart === S.chartMode);
    });
    const titles = { equity: '资产净值曲线', drawdown: '回撤曲线', kline: 'K 线走势' };
    $('chartTitle').textContent = S.chartMode === 'kline'
      ? ('K 线 · ' + (S.klineSymbol || '—'))
      : (S.btResult && S.chartMode === 'equity' ? '回测净值曲线（策略 vs 等权基准）' : titles[S.chartMode]);
  }

  function drawChart() {
    renderChartTabs();
    if (S.chartMode === 'kline') {
      drawKline();
      return;
    }
    if (S.chartMode === 'drawdown') {
      drawDrawdown();
      return;
    }
    drawEquity();
  }

  function chartContext() {
    const canvas = $('mainChart');
    const wrap = canvas.parentElement;
    const cssWidth = wrap.clientWidth || 640;
    // 高度交给 CSS flex 决定：右侧盘口面板更高时，图表自动撑满，不留白
    const cssHeight = Math.max(240, canvas.clientHeight || 268);
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(cssWidth * dpr);
    canvas.height = Math.round(cssHeight * dpr);
    canvas.style.width = cssWidth + 'px';
    canvas.style.height = cssHeight + 'px';
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssWidth, cssHeight);
    return { ctx, w: cssWidth, h: cssHeight };
  }

  function drawAxes(ctx, w, h, pad, minY, maxY, minX, maxX, isDate) {
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;
    ctx.font = '10px ui-monospace, Consolas, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    const gridCount = 4;
    for (let i = 0; i <= gridCount; i++) {
      const value = minY + ((maxY - minY) * i) / gridCount;
      const y = pad.top + (1 - (value - minY) / (maxY - minY)) * plotH;
      ctx.strokeStyle = cssVar('--border-soft', '#EFE8DD');
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(compact(value), pad.left - 8, y);
    }

    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const labelCount = Math.min(6, Math.max(2, Math.floor(plotW / 110)));
    for (let i = 0; i < labelCount; i++) {
      const ratio = labelCount === 1 ? 0 : i / (labelCount - 1);
      const x = pad.left + plotW * ratio;
      const ts = minX + (maxX - minX) * ratio;
      const d = new Date(ts * 1000);
      const p2 = (v) => String(v).padStart(2, '0');
      const label = isDate
        ? (p2(d.getMonth() + 1) + '-' + p2(d.getDate()))
        : (p2(d.getHours()) + ':' + p2(d.getMinutes()));
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(label, x, h - pad.bottom + 8);
    }
    return { plotW, plotH };
  }

  function seriesPoints() {
    const bt = S.btResult;
    if (bt && bt.ok && bt.equity_curve && bt.equity_curve.length > 1 && !S.running) {
      return {
        main: bt.equity_curve.map((p) => ({ x: p.ts, y: p.total })),
        benchmark: (bt.benchmark_curve || []).map((p) => ({ x: p.ts, y: p.total })),
        label: '策略净值',
        isBacktest: true,
      };
    }
    const st = S.lastState;
    const eq = (st && st.equity) || [];
    return {
      main: eq.map((p) => ({ x: p.ts, y: p.total })),
      benchmark: [],
      label: '总资产',
      isBacktest: false,
    };
  }

  function drawEquity() {
    const { ctx, w, h } = chartContext();
    const data = seriesPoints();
    const series = [];
    if (data.main.length > 1) {
      series.push({ name: data.label, color: cssVar('--accent', '#C96442'),
                    points: data.main, fill: true });
    }
    if (data.benchmark.length > 1) {
      series.push({ name: '等权基准', color: cssVar('--text-faint', '#8B8378'),
                    points: data.benchmark, dashed: true });
    }

    $('chartLegend').innerHTML = series.map((s) => `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${s.color}"></span>${esc(s.name)}
      </span>`).join('');
    $('chartEmpty').classList.toggle('hidden', series.length > 0);
    if (!series.length) return;

    const all = series.flatMap((s) => s.points);
    const pad = { left: 72, right: 18, top: 14, bottom: 26 };
    let minY = Math.min(...all.map((p) => p.y));
    let maxY = Math.max(...all.map((p) => p.y));
    if (maxY - minY < 1e-9) { maxY += 1; minY -= 1; }
    const padY = (maxY - minY) * 0.1;
    minY -= padY; maxY += padY;
    const minX = Math.min(...all.map((p) => p.x));
    const maxX = Math.max(...all.map((p) => p.x));
    const { plotW, plotH } = drawAxes(ctx, w, h, pad, minY, maxY, minX, maxX, data.isBacktest);

    const spanX = maxX - minX || 1;
    const toX = (x) => pad.left + ((x - minX) / spanX) * plotW;
    const toY = (y) => pad.top + (1 - (y - minY) / (maxY - minY)) * plotH;

    series.forEach((s) => {
      if (s.points.length < 2) return;
      if (s.fill) {
        const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
        grad.addColorStop(0, withAlpha(s.color, 0.12));
        grad.addColorStop(1, withAlpha(s.color, 0));
        ctx.beginPath();
        ctx.moveTo(toX(s.points[0].x), toY(s.points[0].y));
        s.points.forEach((p) => ctx.lineTo(toX(p.x), toY(p.y)));
        ctx.lineTo(toX(s.points[s.points.length - 1].x), pad.top + plotH);
        ctx.lineTo(toX(s.points[0].x), pad.top + plotH);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }

      ctx.beginPath();
      s.points.forEach((p, i) => {
        const x = toX(p.x), y = toY(p.y);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 1.8;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.setLineDash(s.dashed ? [4, 4] : []);
      ctx.stroke();
      ctx.setLineDash([]);

      const last = s.points[s.points.length - 1];
      ctx.beginPath();
      ctx.arc(toX(last.x), toY(last.y), 3, 0, Math.PI * 2);
      ctx.fillStyle = s.color;
      ctx.fill();
    });
  }

  function drawDrawdown() {
    const { ctx, w, h } = chartContext();
    const bt = S.btResult;
    let points = [];
    let isBacktest = false;

    if (bt && bt.ok && bt.metrics && (bt.metrics.drawdown_series || []).length > 1 && !S.running) {
      points = bt.metrics.drawdown_series.map((p) => ({ x: p.ts, y: p.drawdown }));
      isBacktest = true;
    } else {
      const eq = (S.lastState && S.lastState.equity) || [];
      let peak = 0;
      points = eq.map((p) => {
        peak = Math.max(peak, p.total);
        return { x: p.ts, y: peak ? -(peak - p.total) / peak * 100 : 0 };
      });
    }

    $('chartLegend').innerHTML = points.length
      ? '<span class="legend-item"><span class="legend-swatch" style="background:'
        + cssVar('--down', '#2F6B4F') + '"></span>回撤（%）</span>'
      : '';
    $('chartEmpty').classList.toggle('hidden', points.length > 1);
    $('chartEmpty').textContent = points.length > 1 ? '' : '跑一次回测，或让模拟盘运行一段时间，这里会画出回撤曲线';
    if (points.length < 2) return;

    const pad = { left: 64, right: 18, top: 14, bottom: 26 };
    const minY = Math.min(...points.map((p) => p.y)) * 1.1 || -1;
    const maxY = 0;
    const minX = Math.min(...points.map((p) => p.x));
    const maxX = Math.max(...points.map((p) => p.x));
    const { plotW, plotH } = drawAxes(ctx, w, h, pad, minY, maxY, minX, maxX, isBacktest);

    const spanX = maxX - minX || 1;
    const toX = (x) => pad.left + ((x - minX) / spanX) * plotW;
    const toY = (y) => pad.top + (1 - (y - minY) / (maxY - minY)) * plotH;

    const color = cssVar('--down', '#2F6B4F');
    const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
    grad.addColorStop(0, withAlpha(color, 0.02));
    grad.addColorStop(1, withAlpha(color, 0.22));

    ctx.beginPath();
    ctx.moveTo(toX(points[0].x), pad.top);
    points.forEach((p) => ctx.lineTo(toX(p.x), toY(p.y)));
    ctx.lineTo(toX(points[points.length - 1].x), pad.top);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    points.forEach((p, i) => {
      const x = toX(p.x), y = toY(p.y);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.stroke();
  }

  function drawKline() {
    const { ctx, w, h } = chartContext();
    const bars = S.klines || [];
    const trades = (S.btResult && S.btResult.trades) || [];

    if (bars.length < 5) {
      $('chartEmpty').classList.remove('hidden');
      $('chartEmpty').textContent = '正在加载 K 线…';
      $('chartLegend').innerHTML = '';
      return;
    }
    $('chartEmpty').classList.add('hidden');

    const closes = bars.map((b) => b.close);
    const ma7 = sma(closes, 7);
    const ma25 = sma(closes, 25);
    const pad = { left: 68, right: 16, top: 14, bottom: 26 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    let minY = Math.min(...bars.map((b) => b.low));
    let maxY = Math.max(...bars.map((b) => b.high));
    const padY = (maxY - minY) * 0.06 || 1;
    minY -= padY; maxY += padY;

    const toY = (v) => pad.top + (1 - (v - minY) / (maxY - minY)) * plotH;
    const step = plotW / bars.length;
    const toX = (i) => pad.left + step * (i + 0.5);

    // 网格 + Y 轴
    ctx.font = '10px ui-monospace, Consolas, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let i = 0; i <= 4; i++) {
      const value = minY + ((maxY - minY) * i) / 4;
      const y = toY(value);
      ctx.strokeStyle = cssVar('--border-soft', '#EFE8DD');
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(priceText(value), pad.left - 8, y);
    }

    // X 轴
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const labelCount = Math.min(6, Math.max(2, Math.floor(plotW / 110)));
    for (let i = 0; i < labelCount; i++) {
      const idx = Math.floor((bars.length - 1) * (labelCount === 1 ? 0 : i / (labelCount - 1)));
      const d = new Date(bars[idx].ts * 1000);
      const p2 = (v) => String(v).padStart(2, '0');
      ctx.fillStyle = cssVar('--text-faint', '#8B8378');
      ctx.fillText(p2(d.getMonth() + 1) + '-' + p2(d.getDate()), toX(idx), h - pad.bottom + 8);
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
      const top = Math.min(yOpen, yClose);
      const height = Math.max(1, Math.abs(yClose - yOpen));
      ctx.fillRect(x - bodyW / 2, top, bodyW, height);
    });

    // 均线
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
      ctx.setLineDash([]);
      ctx.stroke();
    };
    drawMa(ma7, cssVar('--warn', '#A8792B'));
    drawMa(ma25, cssVar('--accent-text', '#A94E30'));

    // 成交标记（只画当前币种）
    const symbol = S.klineSymbol;
    const indexOfTs = new Map(bars.map((b, i) => [b.ts, i]));
    trades.filter((t) => t.symbol === symbol).forEach((t) => {
      // 找到时间最接近的一根 K 线
      let idx = indexOfTs.get(t.ts);
      if (idx == null) {
        let best = 0, bestDiff = Infinity;
        bars.forEach((b, i) => {
          const diff = Math.abs(b.ts - t.ts);
          if (diff < bestDiff) { bestDiff = diff; best = i; }
        });
        idx = best;
      }
      const x = toX(idx);
      const y = toY(t.price);
      const buy = t.side === 'buy';
      const color = buy ? upColor : downColor;
      ctx.beginPath();
      if (buy) {
        ctx.moveTo(x, y - 9);
        ctx.lineTo(x - 4.5, y - 2);
        ctx.lineTo(x + 4.5, y - 2);
      } else {
        ctx.moveTo(x, y + 9);
        ctx.lineTo(x - 4.5, y + 2);
        ctx.lineTo(x + 4.5, y + 2);
      }
      ctx.closePath();
      ctx.fillStyle = color;
      ctx.fill();
    });

    $('chartLegend').innerHTML = [
      ['MA7', cssVar('--warn', '#A8792B')],
      ['MA25', cssVar('--accent-text', '#A94E30')],
    ].map(([label, color]) => `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${color}"></span>${label}
      </span>`).join('');
  }

  // ============================================================ 盘口
  function selectBookSymbol(symbol) {
    S.bookSymbol = symbol;
    S.klineSymbol = symbol;
    const sel = $('bookSelect');
    if (sel && sel.value !== symbol) sel.value = symbol;
    const priceInput = $('orderPrice');
    if (priceInput) priceInput.value = '';
    loadDepth();
    loadKlines();
  }

  function renderBookSelect() {
    const sel = $('bookSelect');
    if (!sel) return;
    sel.innerHTML = S.universe.map((it) =>
      `<option value="${esc(it.symbol)}"${it.symbol === S.bookSymbol ? ' selected' : ''}>${esc(it.symbol)}</option>`
    ).join('');
  }

  async function loadDepth() {
    if (!S.bookSymbol) return;
    try {
      S.book = await api('/api/depth?symbol=' + encodeURIComponent(S.bookSymbol));
      renderBook();
    } catch (err) {
      $('bookHint').textContent = '盘口不可用';
    }
  }

  async function loadKlines() {
    if (!S.klineSymbol) return;
    try {
      const resp = await api('/api/klines?symbol=' + encodeURIComponent(S.klineSymbol) + '&limit=240');
      S.klines = resp.items || [];
      if (S.chartMode === 'kline') drawChart();
    } catch (err) {
      S.klines = [];
      if (S.chartMode === 'kline') drawChart();
    }
  }

  function renderBook() {
    const book = S.book;
    if (!book) return;
    $('bookSymbol').textContent = book.symbol;
    $('bookSpread').textContent = '价差 ' + num(book.spread_bps, 2) + ' bp';
    $('bookLast').textContent = priceText(book.last);

    const quote = (S.lastState && (S.lastState.quotes || []).find((q) => q.symbol === book.symbol))
      || S.universe.find((u) => u.symbol === book.symbol) || {};
    $('bookChange').textContent = quote.change_pct != null ? pct(quote.change_pct) : '';
    $('bookChange').className = pnlClass(quote.change_pct);

    const maxQty = Math.max(
      ...(book.asks || []).map((l) => l.qty),
      ...(book.bids || []).map((l) => l.qty), 1);

    const rowHtml = (level, side) => `
      <div class="book-row ${side}">
        <span class="depth" style="width:${Math.min(100, level.qty / maxQty * 100)}%"></span>
        <span>${priceText(level.price)}</span>
        <span>${level.qty.toFixed(4)}</span>
      </div>`;

    $('bookAsks').innerHTML = (book.asks || []).slice().reverse().map((l) => rowHtml(l, 'ask')).join('');
    $('bookBids').innerHTML = (book.bids || []).map((l) => rowHtml(l, 'bid')).join('');

    // 价格默认填最新价
    const priceInput = $('orderPrice');
    if (priceInput && !priceInput.value) priceInput.value = book.last;
    updateOrderAmount();
  }

  function updateOrderAmount() {
    const price = Number($('orderPrice').value) || Number(S.book && S.book.last) || 0;
    const qty = Number($('orderQty').value) || 0;
    $('orderAmount').value = price && qty ? money(price * qty) : '—';
  }

  function updateOrderSubmitLabel() {
    const btn = $('orderSubmit');
    if (!btn) return;
    const act = actionText(S.orderSide, S.orderDirection);
    btn.textContent = `${act}验证撮合`;
    btn.classList.toggle('sell', S.orderSide === 'sell');
  }

  function setOrderDirection(dir) {
    S.orderDirection = dir === 'short' ? 'short' : 'long';
    document.querySelectorAll('#orderDir button').forEach((b) => {
      b.className = b.dataset.dir === S.orderDirection
        ? (S.orderDirection === 'long' ? 'active-long' : 'active-short') : '';
    });
    // 切到做空时默认「卖出=开空」，切回做多时默认「买入=开多」
    S.orderSide = S.orderDirection === 'short' ? 'sell' : 'buy';
    document.querySelectorAll('#orderSide button').forEach((b) => {
      b.className = b.dataset.side === S.orderSide
        ? (S.orderSide === 'buy' ? 'active-buy' : 'active-sell') : '';
    });
    updateOrderSubmitLabel();
  }

  // ============================================================ 回测渲染
  const LIVE_LABELS = ['总资产', '今日盈亏', '持仓市值', '可用现金'];
  const BT_LABELS = ['总收益率', '年化收益', '最大回撤', '夏普比率'];

  function setKpiLabels(labels) {
    labels.forEach((text, i) => {
      const el = $('kpiLabel' + (i + 1));
      if (el) el.textContent = text;
    });
  }

  function renderBacktest(result) {
    S.btResult = result;
    S.chartMode = 'equity';
    setKpiLabels(BT_LABELS);
    const m = result.metrics || {};

    $('statusDot').className = 'dot';
    $('statusText').textContent = '回测完成';
    $('pillMode').textContent = '回测';
    $('pillStrategy').textContent = (result.strategy && result.strategy.name) || '—';

    $('kpiAsset').textContent = pct(m.total_return);
    $('kpiAsset').className = 'kpi-value ' + pnlClass(m.total_return);
    $('kpiAssetSub').textContent = '期末 ' + money(m.final) + ' USDT'
      + (Number(result.leverage || 1) > 1 ? ` · ${result.leverage}x 杠杆` : '')
      + (result.liquidations ? ` · 强平 ${result.liquidations} 次` : '');
    $('kpiDayPnl').textContent = pct(m.annual_return);
    $('kpiDayPnl').className = 'kpi-value ' + pnlClass(m.annual_return);
    $('kpiDayPnlSub').textContent = `基于 ${m.trading_bars} 根 K 线折算`
      + (m.annual_reliable ? '' : '（样本偏短，年化仅供参考）');
    $('kpiMarketValue').textContent = '-' + num(m.max_drawdown) + '%';
    $('kpiMarketValue').className = 'kpi-value down';
    $('kpiPositions').textContent = `共 ${m.trading_bars} 根 K 线 · ${result.symbols.length} 个币种`;
    $('kpiCash').textContent = num(m.sharpe);
    $('kpiCash').className = 'kpi-value';
    $('kpiFee').textContent = `胜率 ${num(m.win_rate, 1)}% · ${m.trade_count} 笔成交`;

    drawChart();
    renderMetrics(null, m);

    $('pane-orders').innerHTML = '<div class="empty-hint">回测不产生真实委托<br>成交明细请看「成交明细」页</div>';
    $('pane-scan').innerHTML = '<div class="empty-hint">回测模式没有实时扫描<br>切换「K 线」标签可以看买卖点标记</div>';
    $('pane-positions').innerHTML = result.final && result.final.positions && result.final.positions.length
      ? renderFinalPositions(result.final.positions)
      : '<div class="empty-hint">回测结束时已清空所有持仓</div>';
    $('pane-logs').innerHTML = '<div class="empty-hint">回测为一次性计算，无实时日志</div>';
    renderTrades([]);

    switchTab('trades');
    toast(`回测完成：收益 ${pct(m.total_return)}，最大回撤 ${num(m.max_drawdown)}%`);
  }

  function renderFinalPositions(rows) {
    return `<table>
      <thead><tr><th>交易对</th><th>名称</th><th>方向</th><th class="num">数量</th>
      <th class="num">成本价</th><th class="num">现价</th><th class="num">市值</th>
      <th class="num">浮动盈亏</th></tr></thead>
      <tbody>${rows.map((p) => `
        <tr>
          <td class="td-symbol">${esc(p.symbol)}</td>
          <td class="td-name">${esc(p.name)}</td>
          <td><span class="dir-tag ${p.direction === 'short' || p.qty < 0 ? 'short' : 'long'}">${(p.direction === 'short' || p.qty < 0) ? '做空' : '做多'}</span></td>
          <td class="num">${qtyText(Math.abs(p.qty))}</td>
          <td class="num">${priceText(p.avg_cost)}</td>
          <td class="num">${priceText(p.last)}</td>
          <td class="num">${money(p.market_value)}</td>
          <td class="num ${pnlClass(p.pnl)}">${money(p.pnl)}</td>
        </tr>`).join('')}</tbody></table>`;
  }

  // ============================================================ 交互
  function switchTab(name) {
    S.tab = name;
    document.querySelectorAll('.tab').forEach((el) => {
      el.classList.toggle('active', el.dataset.tab === name);
    });
    document.querySelectorAll('.tab-pane').forEach((el) => {
      el.classList.toggle('active', el.id === 'pane-' + name);
    });
    if (name === 'sentiment') loadSentiment();
  }

  async function handleStart() {
    const btn = $('btnStart');
    btn.disabled = true;

    try {
      if (S.mode === 'backtest') {
        btn.textContent = '回测中…';
        const result = await api('/api/backtest', {
          method: 'POST',
          body: {
            strategy: S.strategyKey,
            params: S.params,
            symbols: Array.from(S.selected),
            capital: Number($('capitalInput').value) || 100000,
            leverage: S.leverage,
            days: 2000,
          },
        });
        renderBacktest(result);
      } else {
        if (S.mode === 'semi' && S.selected.size === 0) {
          toast('半自动模式请先在左侧勾选要盯的币种', 'warn');
          btn.disabled = false;
          return;
        }
        S.btResult = null;
        setKpiLabels(LIVE_LABELS);
        const st = await api('/api/session/start', {
          method: 'POST',
          body: {
            mode: S.mode,
            strategy: S.strategyKey,
            params: S.params,
            symbols: Array.from(S.selected),
            capital: Number($('capitalInput').value) || 100000,
            leverage: S.leverage,
          },
        });
        applyState(st);
        startPolling();
        toast(S.leverage > 1 ? `已开始运行（${S.leverage}x 杠杆）` : '已开始运行');
      }
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = S.mode === 'backtest' ? '开始回测' : '开始运行';
    }
  }

  async function handleStop() {
    try {
      await api('/api/session/stop', { method: 'POST', body: {} });
      stopPolling();
      const st = await api('/api/state');
      applyState(st);
      toast('已停止运行');
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function handlePause() {
    try {
      if (S.paused) {
        await api('/api/session/resume', { method: 'POST', body: {} });
        toast('已恢复运行');
      } else {
        await api('/api/session/pause', { method: 'POST', body: {} });
        toast('已暂停，持仓仍会监控止损止盈', 'warn');
      }
      const st = await api('/api/state');
      applyState(st);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function handleConfirm(orderId) {
    try {
      const res = await api('/api/orders/confirm', {
        method: 'POST', body: { order_id: orderId },
      });
      if (res.ok === false) toast(res.message || '确认失败', 'error');
      else toast('已确认下单');
      const st = await api('/api/state');
      applyState(st);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function handleReject(orderId) {
    try {
      await api('/api/orders/reject', { method: 'POST', body: { order_id: orderId } });
      toast('已忽略该委托');
      const st = await api('/api/state');
      applyState(st);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function handleCancel(orderId) {
    try {
      const res = await api('/api/orders/cancel', { method: 'POST', body: { order_id: orderId } });
      if (res.ok === false) toast(res.message || '撤单失败', 'error');
      else toast('已撤单');
      const st = await api('/api/state');
      applyState(st);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function handleManualOrder(ev) {
    ev.preventDefault();
    if (!S.running) return toast('请先启动会话', 'warn');
    const type = $('orderType').value;
    const price = Number($('orderPrice').value) || 0;
    const qty = Number($('orderQty').value) || 0;
    if (qty <= 0) return toast('请填写下单数量', 'warn');
    if (type === 'limit' && price <= 0) return toast('限价单请填写价格', 'warn');

    try {
      const res = await api('/api/orders/place', {
        method: 'POST',
        body: {
          symbol: S.bookSymbol,
          side: S.orderSide,
          direction: S.orderDirection,
          type,
          price,
          qty,
        },
      });
      const order = res.order || {};
      toast(`已提交：${STATUS_TEXT[order.status] || order.status}，成交 ${order.filled_qty || 0} 个`);
      const st = await api('/api/state');
      applyState(st);
      loadDepth();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================ 时间加速
  function renderClock(clock) {
    const group = $('clockGroup');
    const pill = $('pillClock');
    if (!clock || !clock.available) {
      group.classList.add('hidden');
      pill.classList.add('hidden');
      return;
    }
    group.classList.remove('hidden');
    pill.classList.remove('hidden');

    const accelerated = !!clock.accelerated;
    pill.textContent = accelerated ? ('时间 ' + (clock.speed_label || '')) : '实时';
    pill.classList.toggle('warn', accelerated);

    // 内置模拟行情的时钟是固定的，没有可调项：顶栏胶囊已经显示了倍速，
    // 侧栏就不再占一块地方（否则会顶出一个只有标题的空面板）。
    // 接币交所时即使没配管理员，也要显示面板 —— 好让用户看到「需要管理员账号」。
    const readonly = clock.admin === false && (clock.presets || []).length === 0;
    group.classList.toggle('hidden', readonly && clock.source === 'mock');

    $('clockSpeed').textContent = clock.speed_label || '实时';
    if (clock.virtual_time) {
      $('clockMeta').textContent =
        '虚拟时间 ' + clock.virtual_time + (clock.trading_day ? '\n交易日 ' + clock.trading_day : '');
    } else {
      $('clockMeta').textContent = clock.note || '尚未同步';
    }

    const presets = clock.presets || [];
    const sig = JSON.stringify([clock.admin !== false, clock.step_minutes || 0,
      presets.map((p) => p.value), clock.note || '']);
    if (sig !== S.clockSig) {
      S.clockSig = sig;
      const wrap = $('clockPresets');
      wrap.innerHTML = presets.map((p) => {
        const active = Number(p.value) === Number(clock.step_minutes || 0);
        return '<button class="clock-preset' + (active ? ' active' : '') +
          '" data-speed="' + Number(p.value) + '">' + esc(p.label) + '</button>';
      }).join('');
      wrap.querySelectorAll('[data-speed]').forEach((btn) => {
        btn.addEventListener('click', () => applyClockSpeed(Number(btn.dataset.speed)));
      });

      const editable = clock.admin !== false && presets.length > 0;
      // 只读时钟（比如内置模拟行情）没必要占着两行按钮，收起来只显示状态
      group.classList.toggle('readonly', !editable);
      ['btnClockApply', 'btnClockStep', 'btnClockReset'].forEach((id) => {
        $(id).disabled = !editable;
      });
      $('clockCustom').disabled = !editable;
      $('clockHint').textContent = editable
        ? '行情每跳一次，市场时间就往前走这么多分钟（0 = 实时）；步进 / 跳转 / 快进会同步模拟这段时间的行情波动。'
        : (clock.note || '当前行情源的时间只读，不可调整');
    }
  }

  async function clockAction(body, okText) {
    try {
      const res = await api('/api/market/clock', { method: 'POST', body });
      renderClock(res.clock);
      toast(okText);
    } catch (err) {
      toast('时间控制失败：' + err.message, 'error');
    }
  }

  function applyClockSpeed(minutes) {
    return clockAction(
      { action: 'set_speed', minutes },
      minutes > 0 ? ('已加速到 ' + minutes + ' 分钟/tick') : '已切回实时'
    );
  }

  async function loadClock() {
    try {
      renderClock(await api('/api/market/clock'));
    } catch (err) {
      renderClock(null);
    }
  }

  // ============================================================ 市场情绪
  async function loadSentiment() {
    try {
      const res = await api('/api/market/sentiment');
      S.sentiment = (res && res.ok !== false) ? res : null;
    } catch (err) {
      // 情绪面板失败不影响主流程，保留上一份快照
    }
    renderSentimentPanel();
  }

  function renderSentimentPanel() {
    const box = $('pane-sentiment');
    if (!box) return;
    const s = S.sentiment;
    if (!s) {
      box.innerHTML = '<div class="empty-hint">正在读取市场情绪…</div>';
      return;
    }
    const ad = s.advance_decline || {};
    const ls = s.long_short || {};
    const fg = s.fear_greed || {};
    const comps = fg.components || {};
    const idx = Number(fg.index != null ? fg.index : 0);
    const zone = idx >= 56 ? 'greed' : (idx <= 44 ? 'fear' : 'neutral');
    const upRatio = Math.max(0, Math.min(100, Number(ad.up_ratio || 0)));
    const longPct = Math.max(0, Math.min(100, Number(ls.long_pct || 0)));
    const shortPct = Math.max(0, Math.min(100, Number(ls.short_pct || 0)));
    const ratioText = ls.ratio != null
      ? Number(ls.ratio).toFixed(2) + ' : 1'
      : (Number(ls.long_value || 0) > 0 ? '仅多头'
        : (Number(ls.short_value || 0) > 0 ? '仅空头' : '—'));
    const accountsText = s.source === 'exchange' && ls.long_accounts != null
      ? `多头 ${ls.long_accounts} 人 / 空头 ${ls.short_accounts || 0} 人` : '';
    const sourceNote = s.source === 'exchange'
      ? '数据来自币交所全站实时行情与真实持仓'
      : (s.note || '本地模拟行情实时计算（多空持仓比仅统计本账户）');
    const compParts = [
      '动量 ' + num(comps.momentum, 1),
      '广度 ' + num(comps.breadth, 1),
      '波动率 ' + num(comps.volatility, 1),
    ];
    if (comps.rsi != null) compParts.push('RSI ' + num(comps.rsi, 1));

    box.innerHTML = `
      <div class="sent-grid">
        <div class="sent-card">
          <div class="sent-card-head"><span>涨跌家数</span><em>${ad.total || 0} 个交易对</em></div>
          <div class="sent-big">
            <b class="up">${ad.up || 0}</b><span>涨</span>
            <b class="down">${ad.down || 0}</b><span>跌</span>
            <b class="flat">${ad.flat || 0}</b><span>平</span>
          </div>
          <div class="sent-meter"><i class="up" style="width:${upRatio}%"></i></div>
          <div class="sent-detail">
            上涨占比 ${num(ad.up_ratio, 1)}% · 平均涨跌 ${pct(ad.avg_change_pct)}
            ${ad.advance_decline_ratio != null ? ' · 涨跌比 ' + num(ad.advance_decline_ratio, 2) : ''}
          </div>
        </div>
        <div class="sent-card">
          <div class="sent-card-head"><span>多空持仓比</span><em>${esc(accountsText)}</em></div>
          <div class="sent-big"><b>${esc(ratioText)}</b><span>多 / 空</span></div>
          <div class="sent-meter">
            <i class="long" style="width:${longPct}%"></i><i class="short" style="width:${shortPct}%"></i>
          </div>
          <div class="sent-detail">
            多头 ${ls.long_pct != null ? num(ls.long_pct, 1) + '%' : '—'}
            （${money(ls.long_value || 0)} USDT） · 空头
            ${ls.short_pct != null ? num(ls.short_pct, 1) + '%' : '—'}
            （${money(ls.short_value || 0)} USDT）
          </div>
        </div>
        <div class="sent-card">
          <div class="sent-card-head"><span>恐慌贪婪指数</span><em>0 恐慌 ~ 100 贪婪</em></div>
          <div class="sent-big">
            <b class="sent-fg ${zone}">${idx}</b>
            <span class="sent-label ${zone}">${esc(fg.label || '—')}</span>
          </div>
          <div class="sent-meter"><i class="${zone}" style="width:${Math.max(0, Math.min(100, idx))}%"></i></div>
          <div class="sent-detail">${compParts.join(' · ')}</div>
        </div>
      </div>
      <div class="sent-foot">${esc(sourceNote)} · 更新 ${esc(String(s.updated_at || '').slice(11))}</div>`;
  }

  // ============================================================ 自定义策略
  function indicatorSpec(key) {
    return (S.catalog.indicators || []).find((i) => i.key === key) || null;
  }

  function defaultParams(spec) {
    const out = {};
    (spec.params || []).forEach((p) => { out[p.key] = p.default; });
    return out;
  }

  function newRule() {
    return {
      left: { kind: 'indicator', name: 'rsi', params: { period: 14 } },
      op: '<',
      right: { kind: 'value', value: 30 },
    };
  }

  function openStrategyModal(key) {
    const item = key ? S.strategies.find((s) => s.key === key) : null;
    S.editingKey = item && item.custom ? item.key : '';
    $('modalTitle').textContent = S.editingKey ? '编辑策略' : '编写策略';
    $('btnDeleteStrategy').classList.toggle('hidden', !S.editingKey);

    if (item && item.custom && item.definition) {
      const def = item.definition;
      $('ruleName').value = def.name || '';
      $('ruleTagline').value = def.tagline || '';
      $('entryLogic').value = (def.entry && def.entry.logic) || 'and';
      $('exitLogic').value = (def.exit && def.exit.logic) || 'or';
      S.rules.entry = JSON.parse(JSON.stringify((def.entry && def.entry.rules) || []));
      S.rules.exit = JSON.parse(JSON.stringify((def.exit && def.exit.rules) || []));
    } else {
      $('ruleName').value = '';
      $('ruleTagline').value = '';
      $('entryLogic').value = 'and';
      $('exitLogic').value = 'or';
      S.rules.entry = [
        {
          left: { kind: 'indicator', name: 'rsi', params: { period: 14 } },
          op: 'cross_up',
          right: { kind: 'value', value: 30 },
        },
        {
          left: { kind: 'indicator', name: 'price', params: {} },
          op: '>',
          right: { kind: 'indicator', name: 'ma', params: { period: 120 } },
        },
      ];
      S.rules.exit = [
        {
          left: { kind: 'indicator', name: 'rsi', params: { period: 14 } },
          op: '>',
          right: { kind: 'value', value: 70 },
        },
      ];
    }
    if (!S.rules.entry.length) S.rules.entry.push(newRule());
    if (!S.rules.exit.length) S.rules.exit.push(newRule());

    renderRules();
    $('strategyModal').classList.remove('hidden');
  }

  function closeStrategyModal() {
    $('strategyModal').classList.add('hidden');
  }

  function operandSelectHtml(operand) {
    return (S.catalog.indicators || []).map((spec) =>
      `<option value="${esc(spec.key)}"${spec.key === operand.name ? ' selected' : ''}>${esc(spec.label)}</option>`
    ).join('');
  }

  function paramsHtml(operand, side, group, idx) {
    const spec = indicatorSpec(operand.name);
    if (!spec) return '';
    const params = operand.params || {};
    return (spec.params || []).map((p) => `
      <label>${esc(p.label)}
        <input type="number" data-group="${group}" data-idx="${idx}" data-side="${side}"
               data-param="${esc(p.key)}" value="${params[p.key] != null ? params[p.key] : p.default}"
               min="${p.min}" max="${p.max}" step="any">
      </label>`).join('');
  }

  function ruleRowHtml(rule, group, idx) {
    const leftSpec = indicatorSpec(rule.left.name);
    const rightIsValue = rule.right.kind === 'value';
    return `
      <div class="rule-row" data-group="${group}" data-idx="${idx}">
        <select class="r-left" data-group="${group}" data-idx="${idx}">
          ${operandSelectHtml(rule.left)}
        </select>
        <div class="rule-params" data-role="left-params">
          ${leftSpec ? paramsHtml(rule.left, 'left', group, idx) : ''}
        </div>
        <select class="r-op" data-group="${group}" data-idx="${idx}">
          ${(S.catalog.operators || []).map((op) =>
            `<option value="${esc(op.key)}"${op.key === rule.op ? ' selected' : ''}>${esc(op.label)}</option>`
          ).join('')}
        </select>
        <select class="r-rkind" data-group="${group}" data-idx="${idx}">
          <option value="value"${rightIsValue ? ' selected' : ''}>数值</option>
          <option value="indicator"${rightIsValue ? '' : ' selected'}>指标</option>
        </select>
        <div class="rule-params" data-role="right-body">
          ${rightIsValue
            ? `<input type="number" data-group="${group}" data-idx="${idx}" data-side="right-value"
                      value="${rule.right.value != null ? rule.right.value : 0}" step="any">`
            : `<select class="r-rname" data-group="${group}" data-idx="${idx}">
                 ${operandSelectHtml(rule.right)}
               </select>
               ${paramsHtml(rule.right, 'right', group, idx)}`}
        </div>
        <button class="rule-del" data-group="${group}" data-idx="${idx}" title="删除这条">×</button>
      </div>`;
  }

  function renderRules() {
    ['entry', 'exit'].forEach((group) => {
      const box = group === 'entry' ? $('entryRules') : $('exitRules');
      box.innerHTML = S.rules[group].map((rule, idx) => ruleRowHtml(rule, group, idx)).join('');
    });
    renderRulePreview();
  }

  function renderRulePreview() {
    const labelOf = (operand) => {
      if (operand.kind === 'value') return String(operand.value);
      const spec = indicatorSpec(operand.name);
      if (!spec) return operand.name;
      const params = operand.params || {};
      const values = (spec.params || []).map((p) => params[p.key] != null ? params[p.key] : p.default);
      return values.length ? `${spec.label}(${values.join(',')})` : spec.label;
    };
    const opLabel = (key) => {
      const op = (S.catalog.operators || []).find((o) => o.key === key);
      return op ? op.label : key;
    };
    const groupText = (group, verb) => {
      const rules = S.rules[group];
      if (!rules.length) return '';
      const logic = group === 'entry' ? $('entryLogic').value : $('exitLogic').value;
      const joiner = logic === 'and' ? ' 且 ' : ' 或 ';
      const body = rules.map((r) => `${labelOf(r.left)} ${opLabel(r.op)} ${labelOf(r.right)}`).join(joiner);
      return `${verb}：${body}`;
    };
    const text = [groupText('entry', '买入'), groupText('exit', '卖出')].filter(Boolean).join('\n');
    $('rulePreview').textContent = text || '条件写好后，这里会显示人话版本的策略说明。';
  }

  function syncRuleFromEvent(el) {
    const group = el.dataset.group;
    const idx = Number(el.dataset.idx);
    const rule = S.rules[group] && S.rules[group][idx];
    if (!rule) return null;
    return { group, idx, rule };
  }

  function bindRuleEvents() {
    ['entryRules', 'exitRules'].forEach((id) => {
      const box = $(id);
      box.addEventListener('change', (ev) => {
        const el = ev.target;
        const ctx = syncRuleFromEvent(el);
        if (!ctx) return;
        const { group, rule } = ctx;

        if (el.classList.contains('r-left')) {
          const spec = indicatorSpec(el.value);
          rule.left = { kind: 'indicator', name: el.value, params: spec ? defaultParams(spec) : {} };
          renderRules();
          return;
        }
        if (el.classList.contains('r-op')) {
          rule.op = el.value;
          renderRulePreview();
          return;
        }
        if (el.classList.contains('r-rkind')) {
          if (el.value === 'value') {
            rule.right = { kind: 'value', value: 30 };
          } else {
            const spec = indicatorSpec('ma');
            rule.right = { kind: 'indicator', name: 'ma', params: spec ? defaultParams(spec) : {} };
          }
          renderRules();
          return;
        }
        if (el.classList.contains('r-rname')) {
          const spec = indicatorSpec(el.value);
          rule.right = { kind: 'indicator', name: el.value, params: spec ? defaultParams(spec) : {} };
          renderRules();
          return;
        }
        if (el.dataset.param) {
          const side = el.dataset.side;
          const operand = side === 'left' ? rule.left : rule.right;
          operand.params = operand.params || {};
          operand.params[el.dataset.param] = Number(el.value);
          renderRulePreview();
        }
      });

      box.addEventListener('input', (ev) => {
        const el = ev.target;
        const ctx = syncRuleFromEvent(el);
        if (!ctx) return;
        const { rule } = ctx;
        if (el.dataset.side === 'right-value') {
          rule.right = { kind: 'value', value: Number(el.value) };
          renderRulePreview();
        } else if (el.dataset.param) {
          const side = el.dataset.side;
          const operand = side === 'left' ? rule.left : rule.right;
          operand.params = operand.params || {};
          operand.params[el.dataset.param] = Number(el.value);
          renderRulePreview();
        }
      });

      box.addEventListener('click', (ev) => {
        const btn = ev.target.closest('.rule-del');
        if (!btn) return;
        const group = btn.dataset.group;
        const idx = Number(btn.dataset.idx);
        S.rules[group].splice(idx, 1);
        if (!S.rules[group].length) S.rules[group].push(newRule());
        renderRules();
      });
    });
  }

  async function saveStrategy() {
    const name = $('ruleName').value.trim();
    if (!name) return toast('请给策略起个名字', 'warn');
    const payload = {
      name,
      tagline: $('ruleTagline').value.trim(),
      entry: { logic: $('entryLogic').value, rules: S.rules.entry },
      exit: { logic: $('exitLogic').value, rules: S.rules.exit },
    };
    if (S.editingKey) payload.key = S.editingKey;

    try {
      const path = S.editingKey
        ? '/api/strategies/custom/update'
        : '/api/strategies/custom/create';
      const res = await api(path, { method: 'POST', body: payload });
      const item = res.item || {};
      const stg = await api('/api/strategies');
      S.strategies = stg.items || [];
      closeStrategyModal();
      selectStrategy(item.key || S.strategyKey);
      toast('策略已保存：' + (item.name || name));
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function deleteStrategy() {
    if (!S.editingKey) return;
    if (!confirm('确定删除这个自定义策略？删除后不可恢复。')) return;
    try {
      await api('/api/strategies/custom/delete', {
        method: 'POST', body: { key: S.editingKey },
      });
      const stg = await api('/api/strategies');
      S.strategies = stg.items || [];
      closeStrategyModal();
      selectStrategy(S.strategies[0] ? S.strategies[0].key : '');
      toast('策略已删除');
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================ 轮询
  function startPolling() {
    stopPolling();
    S.pollTimer = setInterval(async () => {
      try {
        const st = await api('/api/state');
        applyState(st);
        if (S.chartMode === 'kline') loadKlines();
        if (!st.running) stopPolling();
      } catch (err) {
        // 轮询失败不弹窗，避免刷屏
      }
    }, 1800);
  }

  function stopPolling() {
    if (S.pollTimer) {
      clearInterval(S.pollTimer);
      S.pollTimer = null;
    }
  }

  // ============================================================ 事件绑定
  function bindEvents() {
    document.querySelectorAll('.mode-item').forEach((el) => {
      el.addEventListener('click', () => setMode(el.dataset.mode));
    });

    // 点顶栏的时间胶囊，直接跳到左侧「市场时间」面板，省得在长侧栏里找
    $('pillClock').addEventListener('click', () => {
      const group = $('clockGroup');
      if (group.classList.contains('hidden')) return;
      group.scrollIntoView({ behavior: 'smooth', block: 'center' });
      group.classList.add('flash');
      setTimeout(() => group.classList.remove('flash'), 1400);
    });

    $('btnStrategyDesc').addEventListener('click', () => {
      $('strategyDesc').classList.toggle('show');
    });

    $('btnStart').addEventListener('click', handleStart);
    $('btnStop').addEventListener('click', handleStop);
    $('btnPause').addEventListener('click', handlePause);

    // 用户一旦手动改过初始资金，就不再拿存档去覆盖它
    $('capitalInput').addEventListener('input', () => {
      S.capitalTouched = true;
    });

    // 杠杆选择：会话运行中不允许改（杠杆是启动时同步给交易所的）
    document.querySelectorAll('#leveragePick .lev-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (S.running) return toast('运行中不能修改杠杆，请先停止会话', 'warn');
        S.leverageTouched = true;
        setLeverage(Number(btn.dataset.lev));
      });
    });

    document.querySelectorAll('.chart-tab').forEach((el) => {
      el.addEventListener('click', () => {
        S.chartMode = el.dataset.chart;
        if (S.chartMode === 'kline') loadKlines();
        drawChart();
      });
    });

    $('orderForm').addEventListener('submit', handleManualOrder);
    $('bookSelect').addEventListener('change', (ev) => selectBookSymbol(ev.target.value));
    document.querySelectorAll('#orderDir button').forEach((btn) => {
      btn.addEventListener('click', () => setOrderDirection(btn.dataset.dir));
    });
    document.querySelectorAll('#orderSide button').forEach((btn) => {
      btn.addEventListener('click', () => {
        S.orderSide = btn.dataset.side;
        document.querySelectorAll('#orderSide button').forEach((b) => {
          b.className = b.dataset.side === S.orderSide
            ? (S.orderSide === 'buy' ? 'active-buy' : 'active-sell') : '';
        });
        updateOrderSubmitLabel();
      });
    });
    updateOrderSubmitLabel();
    $('orderPrice').addEventListener('input', updateOrderAmount);
    $('orderQty').addEventListener('input', updateOrderAmount);

    $('btnClockApply').addEventListener('click', () => {
      const minutes = Number($('clockCustom').value);
      if (!Number.isFinite(minutes) || minutes < 0) {
        toast('请输入 0 ~ 1440 之间的分钟数', 'warn');
        return;
      }
      applyClockSpeed(minutes);
    });
    $('btnClockStep').addEventListener('click', () => {
      clockAction({ action: 'step', minutes: 60 }, '市场时间已前进 60 分钟');
    });
    $('btnClockReset').addEventListener('click', () => {
      clockAction({ action: 'reset' }, '已回到实时时间');
    });

    $('btnSelectAll').addEventListener('click', () => {
      S.universe.forEach((it) => S.selected.add(it.symbol));
      renderUniverse($('universeSearch').value);
    });
    $('btnClearAll').addEventListener('click', () => {
      S.selected.clear();
      renderUniverse($('universeSearch').value);
    });

    let searchTimer = null;
    $('universeSearch').addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => renderUniverse(e.target.value), 150);
    });

    document.querySelectorAll('.tab').forEach((el) => {
      el.addEventListener('click', () => switchTab(el.dataset.tab));
    });

    // 自定义策略
    $('btnNewStrategy').addEventListener('click', () => {
      if (S.running) return toast('运行中不能编辑策略，请先停止', 'warn');
      openStrategyModal('');
    });
    $('btnEditStrategy').addEventListener('click', () => {
      if (S.running) return toast('运行中不能编辑策略，请先停止', 'warn');
      const item = S.strategies.find((s) => s.key === S.strategyKey);
      if (!item || !item.custom) return toast('内置策略不能编辑，可以新建一个', 'warn');
      openStrategyModal(item.key);
    });
    $('modalClose').addEventListener('click', closeStrategyModal);
    $('btnCancelStrategy').addEventListener('click', closeStrategyModal);
    $('btnSaveStrategy').addEventListener('click', saveStrategy);
    $('btnDeleteStrategy').addEventListener('click', deleteStrategy);
    $('strategyModal').addEventListener('click', (ev) => {
      if (ev.target === $('strategyModal')) closeStrategyModal();
    });
    $('entryLogic').addEventListener('change', renderRulePreview);
    $('exitLogic').addEventListener('change', renderRulePreview);
    document.querySelectorAll('[data-add]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const group = btn.dataset.add;
        if (S.rules[group].length >= (S.catalog.max_rules || 8)) {
          return toast('最多 8 条条件，够用了', 'warn');
        }
        S.rules[group].push(newRule());
        renderRules();
      });
    });
    bindRuleEvents();

    window.addEventListener('resize', () => drawChart());
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && !$('strategyModal').classList.contains('hidden')) {
        closeStrategyModal();
      }
    });
  }

  document.addEventListener('DOMContentLoaded', init);
})();
