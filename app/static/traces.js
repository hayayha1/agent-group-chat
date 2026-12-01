/* Trace waterfall & Audit log viewer */
(() => {
  const KIND_META = {
    llm: { label: 'LLM', cls: 'kind-llm' },
    tool: { label: '工具', cls: 'kind-tool' },
    compaction: { label: '压缩', cls: 'kind-compaction' },
    approval: { label: '审批', cls: 'kind-approval' },
    steering: { label: '补充', cls: 'kind-steering' },
    error: { label: '错误', cls: 'kind-error' },
    task: { label: '任务', cls: 'kind-task' },
  };
  let activeTab = 'traces';
  let selectedTraceId = null;
  let lastExportPayload = null;

  function fmtMs(ms) {
    const n = Number(ms || 0);
    if (n < 1000) return `${Math.round(n)}ms`;
    if (n < 60000) return `${(n / 1000).toFixed(2)}s`;
    const m = Math.floor(n / 60000);
    const s = ((n % 60000) / 1000).toFixed(1);
    return `${m}m ${s}s`;
  }

  function fmtTime(iso) {
    if (!iso) return '';
    try { return new Date(iso).toLocaleTimeString(); } catch { return iso; }
  }

  function populateAuditAgents() {
    const sel = $('audit-agent');
    if (!sel) return;
    const prev = sel.value;
    sel.replaceChildren(el('option', '', '全部成员'));
    sel.firstChild.value = '';
    for (const a of (typeof agents !== 'undefined' ? agents : [])) {
      const opt = el('option', '', a.name);
      opt.value = a.id;
      sel.append(opt);
    }
    if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
  }

  function roomQueryParam() {
    const all = $('trace-all-rooms')?.checked;
    return all || !room ? '' : `room_id=${encodeURIComponent(room)}`;
  }

  async function loadTraces(preferredId = null) {
    const list = $('trace-list');
    if (!list) return;
    list.replaceChildren(el('p', 'muted small', '正在加载链路列表…'));
    try {
      const q = roomQueryParam();
      const rows = await api('/api/traces' + (q ? `?${q}&limit=40` : '?limit=40'));
      lastExportPayload = rows;
      list.replaceChildren();
      if (!rows.length) {
        list.append(el('p', 'muted small', '暂无链路追踪记录。发送一条消息后这里会记录每步耗时与操作。'));
        $('trace-detail').replaceChildren(el('p', 'muted', '暂无可展示的链路。'));
        return;
      }
      const targetId = preferredId && rows.some(r => r.trace_id === preferredId)
        ? preferredId
        : (selectedTraceId && rows.some(r => r.trace_id === selectedTraceId) ? selectedTraceId : rows[0].trace_id);
      for (const row of rows) {
        const item = el('button', 'trace-item' + (row.trace_id === targetId ? ' on' : ''));
        item.type = 'button';
        item.dataset.traceId = row.trace_id;
        const top = el('div', 'trace-item-top');
        top.append(
          el('span', 'task-status ' + row.status, (typeof labels !== 'undefined' && labels[row.status]) || row.status),
          el('span', 'trace-dur', fmtMs(row.wall_ms)),
        );
        const title = el('div', 'trace-item-title', row.title || row.trace_id.slice(0, 8));
        const meta = el(
          'div',
          'trace-item-meta',
          `${row.owner_name} · ${row.span_count} 步` +
            (row.child_count ? ` · ${row.child_count} 子任务` : '') +
            ` · LLM ${fmtMs(row.llm_ms)} · 工具 ${fmtMs(row.tool_ms)}` +
            (row.compaction_ms ? ` · 压缩 ${fmtMs(row.compaction_ms)}` : ''),
        );
        item.append(top, title, meta);
        item.addEventListener('click', () => loadTraceDetail(row.trace_id));
        list.append(item);
      }
      await loadTraceDetail(targetId);
    } catch (e) {
      list.replaceChildren(el('p', 'muted small', e.message));
    }
  }

  async function loadTraceDetail(traceId) {
    selectedTraceId = traceId;
    document.querySelectorAll('.trace-item').forEach(n => n.classList.toggle('on', n.dataset.traceId === traceId));
    const box = $('trace-detail');
    if (!box) return;
    box.replaceChildren(el('p', 'muted small', '正在加载时间线…'));
    try {
      const data = await api('/api/traces/' + encodeURIComponent(traceId));
      lastExportPayload = data;
      const b = data.breakdown;
      const wall = Math.max(1, b.wall_ms || 1);
      box.replaceChildren();

      const header = el('div', 'trace-detail-head');
      header.append(
        el('h3', '', data.title),
        el('div', 'muted small', `Trace #${data.trace_id.slice(0, 8)} · ${fmtTime(data.created_at)} · 共 ${b.span_count} 条记录`),
      );
      box.append(header);

      const kpis = el('div', 'trace-kpis');
      const cards = [
        ['总耗时', fmtMs(b.wall_ms), ''],
        ['模型推理', fmtMs(b.llm_ms), 'kind-llm'],
        ['工具执行', fmtMs(b.tool_ms), 'kind-tool'],
        ['上下文压缩', fmtMs(b.compaction_ms), b.compaction_ms > 10000 ? 'slow' : 'kind-compaction'],
        ['人工审批', fmtMs(b.approval_ms), 'kind-approval'],
        ['Tokens (入/出)', `${b.input_tokens || 0} / ${b.output_tokens || 0}`, ''],
      ];
      for (const [k, v, cls] of cards) {
        const c = el('div', 'trace-kpi ' + cls);
        c.append(el('small', '', k), el('strong', '', v));
        kpis.append(c);
      }
      box.append(kpis);

      if (data.tasks?.length > 1) {
        const subRow = el('div', 'trace-subtasks');
        for (const t of data.tasks) {
          const pill = el('span', 'trace-task-chip', `${t.owner_name} · ${t.title.slice(0, 26)} (${fmtMs(t.duration_ms)})`);
          subRow.append(pill);
        }
        box.append(subRow);
      }

      const wf = el('div', 'trace-waterfall');
      if (!data.spans?.length) {
        wf.append(el('p', 'muted small', '该任务暂无细粒度步骤记录（可能是旧历史任务或纯静态响应）。'));
      } else {
        for (const span of data.spans) {
          const meta = KIND_META[span.kind] || { label: span.kind, cls: '' };
          const row = el('div', 'wf-row' + (span.duration_ms >= 10000 ? ' wf-slow' : '') + (span.status === 'error' ? ' wf-err' : ''));
          const summaryBtn = el('button', 'wf-main');
          summaryBtn.type = 'button';

          const left = el('div', 'wf-info');
          const badge = el('span', 'wf-badge ' + meta.cls, meta.label);
          const who = el('span', 'wf-agent', span.agent_name);
          const text = el('span', 'wf-summary', span.summary || span.name);
          left.append(badge, who, text);

          const track = el('div', 'wf-track');
          const bar = el('div', 'wf-bar ' + meta.cls);
          const leftPct = Math.min(98, (span.offset_ms / wall) * 100);
          const widthPct = Math.max(1.2, Math.min(100 - leftPct, (span.duration_ms / wall) * 100));
          bar.style.left = leftPct.toFixed(2) + '%';
          bar.style.width = widthPct.toFixed(2) + '%';
          track.append(bar);

          const dur = el('span', 'wf-dur', fmtMs(span.duration_ms));
          summaryBtn.append(left, track, dur);

          const detailPre = el('pre', 'wf-detail', JSON.stringify({
            time: `${fmtTime(span.started_at)} → ${fmtTime(span.ended_at)} (+${fmtMs(span.offset_ms)})`,
            agent: `${span.agent_name} (${span.agent_id})`,
            task: span.task_title || span.task_id,
            step: span.step,
            status: span.status,
            duration_ms: span.duration_ms,
            tokens: (span.input_tokens || span.output_tokens) ? { input: span.input_tokens, output: span.output_tokens } : undefined,
            detail: span.detail,
          }, null, 2));
          detailPre.hidden = true;
          summaryBtn.addEventListener('click', () => { detailPre.hidden = !detailPre.hidden; });

          row.append(summaryBtn, detailPre);
          wf.append(row);
        }
      }
      box.append(wf);
    } catch (e) {
      box.replaceChildren(el('p', 'muted small', e.message));
    }
  }

  async function loadAudit() {
    const box = $('audit-list');
    if (!box) return;
    box.replaceChildren(el('p', 'muted small', '正在加载审计日志…'));
    const params = new URLSearchParams();
    if (!$('trace-all-rooms')?.checked && room) params.set('room_id', room);
    const kind = $('audit-kind')?.value;
    const agentId = $('audit-agent')?.value;
    const status = $('audit-status')?.value;
    if (kind) params.set('kind', kind);
    if (agentId) params.set('agent_id', agentId);
    if (status) params.set('status', status);
    params.set('limit', '120');
    try {
      const rows = await api('/api/audit?' + params.toString());
      lastExportPayload = rows;
      box.replaceChildren();
      if (!rows.length) {
        box.append(el('p', 'muted small', '当前筛选条件下暂无审计记录。'));
        return;
      }
      for (const s of rows) {
        const meta = KIND_META[s.kind] || { label: s.kind, cls: '' };
        const row = el('div', 'audit-row' + (s.status === 'error' ? ' wf-err' : ''));
        const head = el('button', 'audit-row-head');
        head.type = 'button';
        head.append(
          el('span', 'audit-time', fmtTime(s.started_at)),
          el('span', 'wf-badge ' + meta.cls, meta.label),
          el('span', 'wf-agent', s.agent_name),
          el('span', 'wf-summary', s.summary || s.name),
          el('span', 'wf-dur', fmtMs(s.duration_ms)),
        );
        const pre = el('pre', 'wf-detail', JSON.stringify(s, null, 2));
        pre.hidden = true;
        head.addEventListener('click', () => { pre.hidden = !pre.hidden; });
        row.append(head, pre);
        box.append(row);
      }
    } catch (e) {
      box.replaceChildren(el('p', 'muted small', e.message));
    }
  }

  function switchTab(tab) {
    activeTab = tab;
    document.querySelectorAll('[data-trace-tab]').forEach(b => b.classList.toggle('on', b.dataset.traceTab === tab));
    $('trace-panel-traces').hidden = tab !== 'traces';
    $('trace-panel-audit').hidden = tab !== 'audit';
    if (tab === 'traces') loadTraces();
    else { populateAuditAgents(); loadAudit(); }
  }

  function openTraceModal(traceId = null) {
    const dlg = $('trace-dialog');
    if (!dlg) return;
    populateAuditAgents();
    if (!dlg.open) dlg.showModal();
    if (traceId) {
      activeTab = 'traces';
      document.querySelectorAll('[data-trace-tab]').forEach(b => b.classList.toggle('on', b.dataset.traceTab === 'traces'));
      $('trace-panel-traces').hidden = false;
      $('trace-panel-audit').hidden = true;
      loadTraces(traceId);
    } else {
      switchTab(activeTab);
    }
  }

  window.openTraceForTask = (taskId) => openTraceModal(taskId);

  $('trace-button')?.addEventListener('click', () => openTraceModal());
  document.querySelectorAll('[data-trace-tab]').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.traceTab)));
  $('trace-refresh')?.addEventListener('click', () => activeTab === 'traces' ? loadTraces(selectedTraceId) : loadAudit());
  $('trace-all-rooms')?.addEventListener('change', () => activeTab === 'traces' ? loadTraces() : loadAudit());
  ['audit-kind', 'audit-agent', 'audit-status'].forEach(id => $(id)?.addEventListener('change', loadAudit));
  $('trace-export')?.addEventListener('click', () => {
    if (!lastExportPayload) return;
    const blob = new Blob([JSON.stringify(lastExportPayload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `trace-audit-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.json`;
    a.click();
    URL.revokeObjectURL(url);
  });
})();
