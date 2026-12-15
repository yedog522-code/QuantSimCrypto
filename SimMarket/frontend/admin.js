/* ============================================================
   SimMarket 控制台（/admin）前端逻辑
   纯原生 JS，无框架、无 CDN。
   页面只有管理员能进；交易端的 token 直接复用。
   ============================================================ */

(function () {
  'use strict';

  const S = {
    token: localStorage.getItem('simmarket_token') || '',
    user: null,
    data: null,          // /api/admin/debug 的状态
    sentiment: null,     // /api/market/sentiment 的市场情绪快照
    snaps: [],           // 资产快照
    stats: null,         // 全局统计
    users: [],
    log: [],             // 本次页面的操作记录
    timer: null,
    bound: false,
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

  function stamp() {
    const now = new Date();
    return [now.getHours(), now.getMinutes(), now.getSeconds()]
      .map((n) => String(n).padStart(2, '0')).join(':');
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
      showLogin('登录已过期，请重新登录');
      throw new Error('登录已过期');
    }
    if (!resp.ok || data.ok === false) {
      const msg = (data && data.error && data.error.message)
        || ('请求失败（' + resp.status + '）');
      throw new Error(msg);
    }
    return data;
  }

  // ============================================================ 启动
  async function init() {
    bindEvents();
    if (S.token) {
      let message = '';
      try {
        const me = await api('/api/auth/me');
        if (me.user && me.user.role === 'admin') {
          S.user = me.user;
          applyUser();
          boot();
          return;
        }
        message = '这个账号不是管理员，请用 admin 登录';
      } catch (e) {
        message = e.message === '登录已过期' ? '' : '登录已失效，请重新登录';
      }
      S.token = '';
      localStorage.removeItem('simmarket_token');
      showLogin(message);
      return;
    }
    showLogin('');
  }

  function showLogin(message) {
    stopPolling();
    $('authMask').classList.remove('hidden');
    $('topbar').classList.add('hidden');
    $('app').classList.add('hidden');
    $('authError').classList.toggle('hidden', !message);
    $('authError').textContent = message || '';
  }

  function applyUser() {
    $('userName').textContent = (S.user && (S.user.display_name || S.user.username)) || '管理员';
  }

  function boot() {
    $('authMask').classList.add('hidden');
    $('topbar').classList.remove('hidden');
    $('app').classList.remove('hidden');
    refresh(true);
    stopPolling();
    S.timer = setInterval(() => refresh(false), 2000);
  }

  function stopPolling() {
    if (S.timer) {
      clearInterval(S.timer);
      S.timer = null;
    }
  }

  async function doLogin() {
    const username = $('authUser').value.trim();
    const password = $('authPass').value;
    $('authSubmit').disabled = true;
    try {
      const res = await api('/api/auth/login', {
        method: 'POST', body: { username, password },
      });
      if (!res.user || res.user.role !== 'admin') {
        throw new Error('这个账号不是管理员，请用 admin 登录');
      }
      S.token = res.token;
      S.user = res.user;
      localStorage.setItem('simmarket_token', S.token);
      applyUser();
      boot();
      toast('已登录控制台');
    } catch (err) {
      $('authError').classList.remove('hidden');
      $('authError').textContent = err.message;
    } finally {
      $('authSubmit').disabled = false;
    }
  }

  // ============================================================ 拉取
  // 以前这里是 Promise.all：四个接口里只要有一个抽风，整页都不刷新，
  // 「用户与资金」就停在旧数字上 —— 看着就是「数据不同步」。
  // 现在改成 allSettled：谁成功就刷谁，失败只提示，不清空已有数据。
  async function refresh(full) {
    const results = await Promise.allSettled([
      api('/api/admin/debug'),
      api('/api/admin/debug/snapshots?limit=30'),
      api('/api/admin/stats'),
      api('/api/admin/users'),
      api('/api/market/sentiment'),
    ]);
    const [statusR, snapsR, statsR, usersR, sentR] = results;

    if (statusR.status === 'fulfilled') S.data = statusR.value;
    if (snapsR.status === 'fulfilled') S.snaps = snapsR.value.items || [];
    if (statsR.status === 'fulfilled') S.stats = statsR.value;
    if (usersR.status === 'fulfilled') S.users = usersR.value.items || [];
    if (sentR.status === 'fulfilled') S.sentiment = sentR.value.sentiment || null;

    render();
    if (full) renderLog();

    const failed = results.find((r) => r.status === 'rejected');
    if (failed && failed.reason && failed.reason.message !== '登录已过期') {
      toast(failed.reason.message, 'error');
    }
  }

  /** 只刷「用户与资金」：注资/重置之后立刻拉一次，不等下一轮轮询。 */
  async function refreshUsers() {
    try {
      const res = await api('/api/admin/users');
      S.users = res.items || [];
      renderUsers();
    } catch (err) {
      if (err.message !== '登录已过期') toast(err.message, 'error');
    }
  }

  // ============================================================ 渲染
  function render() {
    const d = S.data;
    if (d) {
      const c = d.clock || {};
      const e = d.engine || {};
      const paused = !!e.paused;

      $('headline').textContent =
        `模拟时间 ${c.virtual_time || '—'} · ${paused ? '行情已暂停' : (c.speed_label || '实时')}`
        + ` · tick ${e.ticks || 0}`;

      const pill = $('clockPill');
      pill.classList.toggle('accelerated', !!c.accelerated && !paused);
      $('clockText').textContent = paused ? '已暂停' : (c.speed_label || '实时');
      $('clockTime').textContent = c.virtual_time || '—';

      renderOverview();
      renderDebug(d, c, e, paused);
      renderSnapshots();
    }
    // 用户与资金独立渲染：调试台接口抽风也不该拖住资金表
    renderUsers();
    renderSentiment();
  }

  // ------------------------------------------------------------ 市场情绪面板
  function renderSentiment() {
    const box = $('sentPanel');
    if (!box) return;
    const s = S.sentiment;
    if (!s) {
      box.innerHTML = '<div class="empty">正在读取市场情绪…</div>';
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
    const avgChange = Number(ad.avg_change_pct || 0);
    const compParts = [
      '动量 ' + Number(comps.momentum || 0).toFixed(1),
      '广度 ' + Number(comps.breadth || 0).toFixed(1),
      '波动率 ' + Number(comps.volatility || 0).toFixed(1),
    ];
    if (comps.rsi != null) compParts.push('RSI ' + Number(comps.rsi).toFixed(1));

    box.innerHTML = `
      <div class="sent-cards">
        <div class="sent-card">
          <div class="sent-card-head"><span>涨跌家数</span><em>${Number(ad.total || 0)} 个交易对</em></div>
          <div class="sent-big">
            <b class="up">${Number(ad.up || 0)}</b><span>涨</span>
            <b class="down">${Number(ad.down || 0)}</b><span>跌</span>
            <b class="flat">${Number(ad.flat || 0)}</b><span>平</span>
          </div>
          <div class="sent-meter"><i class="up" style="width:${upRatio}%"></i></div>
          <div class="sent-detail">
            上涨占比 ${Number(ad.up_ratio || 0).toFixed(1)}% · 平均涨跌
            ${avgChange >= 0 ? '+' : ''}${avgChange.toFixed(2)}%
            ${ad.advance_decline_ratio != null ? ' · 涨跌比 ' + Number(ad.advance_decline_ratio).toFixed(2) : ''}
          </div>
        </div>
        <div class="sent-card">
          <div class="sent-card-head">
            <span>多空持仓比</span>
            <em>多头 ${Number(ls.long_accounts || 0)} 人 / 空头 ${Number(ls.short_accounts || 0)} 人</em>
          </div>
          <div class="sent-big"><b>${esc(ratioText)}</b><span>多 / 空</span></div>
          <div class="sent-meter dual">
            <i class="long" style="width:${longPct}%"></i><i class="short" style="width:${shortPct}%"></i>
          </div>
          <div class="sent-detail">
            多头 ${ls.long_pct != null ? Number(ls.long_pct).toFixed(1) + '%' : '—'}
            （${money(ls.long_value || 0)} USDT） · 空头
            ${ls.short_pct != null ? Number(ls.short_pct).toFixed(1) + '%' : '—'}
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
      <div class="sent-foot">数据来源：SimMarket 全站实时行情与真实持仓 · 更新 ${esc(String(s.updated_at || '').slice(11))}</div>`;
  }

  function renderOverview() {
    const st = S.stats || {};
    $('ovStats').innerHTML = [
      ['用户', st.users || 0, '个账户'],
      ['委托', st.orders || 0, '挂单中 ' + (st.open_orders || 0)],
      ['成交', st.trades || 0, '笔'],
      ['成交额', money(st.turnover || 0), 'USDT'],
      ['手续费', money(st.fee || 0), 'USDT'],
      ['资产快照', (S.data.counters || {}).snapshots || 0, '条'],
    ].map(([k, v, s]) => `
      <div class="dbg-stat">
        <span>${esc(k)}</span><b>${esc(v)}</b><i>${esc(s)}</i>
      </div>`).join('');
  }

  function renderDebug(d, c, e, paused) {
    const st = d.settle || {};
    const n = d.counters || {};
    const vt = c.virtual_time || '—';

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
      `当前周期 ${st.current_period || '—'} · 上次结算 ${st.last_period || '未结算'}`
      + (st.last_at ? `（${st.last_at}）` : '');

    $('dbgEngineNote').textContent = e.last_error
      ? ('最近一次错误：' + e.last_error)
      : `已跑 ${e.ticks || 0} 个 tick，没有报错。`;
  }

  function renderSnapshots() {
    const box = $('dbgSnapshots');
    const rows = S.snaps || [];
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

  function renderUsers() {
    const box = $('userTable');
    const rows = S.users || [];
    if (!rows.length) {
      box.innerHTML = '<div class="empty">还没有用户</div>';
      return;
    }
    // 列口径与交易端 /api/account 一致：总资产 = 可用 + 冻结 + 持仓市值 - 负债。
    // 只显示「可用」会让有持仓的账户看着像「钱变少了」。
    box.innerHTML = `
      <table>
        <thead><tr>
          <th>账户</th><th>角色</th><th class="num">总资产</th>
          <th class="num">可用</th><th class="num">冻结</th>
          <th class="num">持仓市值</th><th class="num">累计盈亏</th>
          <th class="num">手续费</th><th class="num">杠杆 / 负债</th><th>操作</th>
        </tr></thead>
        <tbody>
        ${rows.map((u) => `
          <tr>
            <td>${esc(u.display_name || u.username)}
              <span class="muted"> · ${esc(u.username)}</span></td>
            <td class="muted">${u.role === 'admin' ? '管理员' : '交易员'}</td>
            <td class="num" title="本金 ${money(u.initial_capital)}">
              <b>${money(u.total_asset)}</b></td>
            <td class="num">${money(u.cash)}</td>
            <td class="num muted">${money(u.frozen_cash)}</td>
            <td class="num">${money(u.market_value)}
              <span class="muted"> · ${u.position_count || 0} 个</span></td>
            <td class="num ${pnlClass(u.total_pnl)}">${money(u.total_pnl)}</td>
            <td class="num muted">${money(u.total_fee)}</td>
            <td class="num" title="累计利息 ${money(u.total_interest)}">
              ${Number(u.leverage || 1)}x
              ${Number(u.debt || 0) > 0.005
                ? `<span class="muted"> · 欠 ${money(u.debt)}</span>` : ''}</td>
            <td>
              <button class="row-btn" data-adjust="${u.id}">注资</button>
              <button class="row-btn danger" data-reset="${u.id}">重置</button>
            </td>
          </tr>`).join('')}
        </tbody>
      </table>`;
  }

  function renderLog() {
    const box = $('dbgLog');
    if (!S.log.length) {
      box.innerHTML = '<div class="empty">还没有调试操作</div>';
      return;
    }
    box.innerHTML = S.log.map((l) => `
      <div class="log-item">
        <span class="t">${l.t}</span><span class="d">${esc(l.text)}</span>
      </div>`).join('');
  }

  function pushLog(text) {
    S.log.unshift({ t: stamp(), text });
    if (S.log.length > 60) S.log.pop();
    renderLog();
  }

  function applyStatus(res) {
    if (res && res.status) {
      S.data = res.status;
      render();
    }
  }

  // ============================================================ 调试动作
  async function applySpeed(minutes) {
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'set_speed', minutes },
    });
    applyStatus(res);
    pushLog(minutes > 0
      ? `加速档位 → ${res.status.clock.speed_label}（${minutes} 分钟/tick）`
      : '已恢复实时速度');
    toast(minutes > 0 ? `已加速到 ${res.status.clock.speed_label}` : '已恢复实时速度');
  }

  async function resetClock() {
    if (!confirm('回到实时？虚拟时间会重置为真实时间，并关闭加速档位。')) return;
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'reset' },
    });
    applyStatus(res);
    pushLog('回到实时 → ' + res.status.clock.virtual_time);
    toast('已回到实时时间');
  }

  async function setPaused(paused) {
    const res = await api('/api/admin/debug/pause', {
      method: 'POST', body: { paused: paused ? 1 : 0 },
    });
    applyStatus(res);
    pushLog(paused ? '行情已暂停（虚拟时间冻结）' : '行情已继续');
    toast(paused ? '已暂停：价格与虚拟时间都停住' : '已继续播放');
  }

  async function stepTime(minutes) {
    if (!Number.isFinite(minutes) || minutes <= 0) {
      return toast('步进分钟数要大于 0', 'warn');
    }
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'step', minutes },
    });
    applyStatus(res);
    pushLog(`前进 ${minutes} 分钟 → ${res.status.clock.virtual_time}`
      + (res.settled ? `（补结算 ${res.period}）` : ''));
    toast(`时间已前进 ${minutes} 分钟`);
  }

  async function gotoTime() {
    const at = $('dbgGoto').value.trim();
    if (!at) return toast('请先填写要跳转到的时间（UTC）', 'warn');
    const res = await api('/api/admin/debug/time', {
      method: 'POST', body: { action: 'jump', at },
    });
    applyStatus(res);
    pushLog(`跳转到 ${at} → ${res.status.clock.virtual_time}`
      + (res.settled ? `（补结算 ${res.period}）` : ''));
    toast('已跳转到 ' + res.status.clock.virtual_time);
  }

  async function fastForward(count) {
    if (!Number.isFinite(count) || count <= 0) {
      return toast('tick 数量要大于 0', 'warn');
    }
    const res = await api('/api/admin/debug/ticks', {
      method: 'POST', body: { count },
    });
    applyStatus(res);
    pushLog(`行情快进 ${res.advanced} tick（累计 ${res.ticks}）`);
    toast(`已快进 ${res.advanced} 个 tick`);
  }

  async function settleNow(times, advance) {
    if (advance && !confirm(`将连续跨过 ${times} 个结算周期并各写一次快照，继续？`)) return;
    const res = await api('/api/admin/debug/settle', {
      method: 'POST', body: { times, advance: advance ? 1 : 0 },
    });
    applyStatus(res);
    const periods = res.periods || [];
    pushLog(advance
      ? `连过 ${periods.length} 个周期 → ${periods[periods.length - 1] || '—'}`
      : `立即结算 ${periods[0] || '—'}`);
    toast(advance ? `已结算 ${periods.length} 个周期` : '已写入本期快照');
    refresh(false);
  }

  async function settleConfig(payload) {
    const res = await api('/api/admin/debug/settle-config', {
      method: 'POST', body: payload,
    });
    applyStatus(res);
    const st = res.status.settle;
    pushLog(`结算设置 → ${st.mode === 'manual' ? '手动' : '自动'} / ${st.period_hours}h`);
    toast(st.mode === 'manual'
      ? '已切换为手动结算'
      : `已切换为每 ${st.period_hours} 小时自动结算`);
  }

  // ============================================================ 用户资金
  async function adjustCash(userId) {
    const amount = Number(prompt('给这个账户加多少 USDT？（负数表示扣减）', '10000'));
    if (!Number.isFinite(amount) || amount === 0) return;
    try {
      await api('/api/admin/adjust', {
        method: 'POST',
        body: { user_id: Number(userId), amount, remark: '控制台注资' },
      });
      toast('资金已调整');
      pushLog(`注资 ${money(amount)} → 账户 #${userId}`);
      await refreshUsers();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function resetUser(userId) {
    if (!confirm('重置这个账户？持仓、挂单和盈亏都会清空。')) return;
    try {
      await api('/api/admin/reset', {
        method: 'POST', body: { user_id: Number(userId) },
      });
      toast('账户已重置');
      pushLog(`重置账户 #${userId}`);
      await refreshUsers();
      refresh(false);
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ============================================================ 事件
  function bindEvents() {
    if (S.bound) return;
    S.bound = true;

    $('authForm').addEventListener('submit', (ev) => {
      ev.preventDefault();
      doLogin();
    });
    $('btnLogout').addEventListener('click', () => {
      S.token = '';
      S.user = null;
      localStorage.removeItem('simmarket_token');
      showLogin('');
    });

    // 调试台：事件委托，重渲染不会丢绑定
    $('app').addEventListener('click', async (ev) => {
      const btn = ev.target.closest('[data-act]');
      if (btn) {
        const act = btn.dataset.act;
        const value = btn.dataset.value;
        try {
          if (act === 'speed') {
            $('dbgSpeedCustom').value = value;
            await applySpeed(Number(value));
          } else if (act === 'apply-speed') {
            await applySpeed(Number($('dbgSpeedCustom').value) || 0);
          } else if (act === 'reset-clock') {
            await resetClock();
          } else if (act === 'pause') {
            await setPaused(value === '1');
          } else if (act === 'tick-once') {
            await fastForward(1);
          } else if (act === 'step') {
            await stepTime(Number(value));
          } else if (act === 'step-custom') {
            await stepTime(Number($('dbgStepCustom').value) || 1);
          } else if (act === 'goto') {
            await gotoTime();
          } else if (act === 'ticks') {
            await fastForward(Number($('dbgTickCount').value) || 1);
          } else if (act === 'settle-once') {
            await settleNow(1, false);
          } else if (act === 'settle-multi') {
            await settleNow(Number($('dbgSettleTimes').value) || 1, true);
          } else if (act === 'settle-mode') {
            await settleConfig({ mode: value });
          } else if (act === 'settle-period') {
            await settleConfig({ hours: Number(value) });
          } else if (act === 'clear-log') {
            S.log = [];
            renderLog();
          }
        } catch (err) {
          toast(err.message, 'error');
        }
        return;
      }

      const adj = ev.target.closest('[data-adjust]');
      if (adj) return adjustCash(adj.dataset.adjust);
      const rst = ev.target.closest('[data-reset]');
      if (rst) return resetUser(rst.dataset.reset);
    });

    $('dbgGoto').addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') gotoTime().catch((e) => toast(e.message, 'error'));
    });
  }

  document.addEventListener('DOMContentLoaded', init);
})();
