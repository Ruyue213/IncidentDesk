import { useEffect, useRef, useState } from 'react';
import type { BusinessEvent, DemoSession, Run, RunStatus } from './types.ts';
import type { Connection } from './useRun.ts';
import { isTerminal } from './state.ts';
import Icon from './Icon.tsx';
import s from './Investigation.module.css';

export const STATUS: Record<RunStatus, string> = {
  QUEUED: '已排队', RUNNING: '执行中', WAITING_APPROVAL: '待人工批准',
  SUCCEEDED: '已完成', FAILED: '执行失败', CANCELLED: '已取消',
};
const connectionLabel = {
  idle: '未选择任务', connecting: '连接中', live: '实时同步',
  reconnecting: '正在重连 · 轮询恢复', complete: '终态已同步',
};
const toolNames: Record<string, string> = {
  get_service_evidence: '服务证据', search_knowledge: '知识检索',
  read_project_file: '配置与文件', search_project: '项目搜索',
  inspect_project: '项目概况', run_business_probe: '业务探针',
  get_metric_history: '历史指标', propose_service_action: '服务操作申请',
  recall_snapshot: '回读原始证据',
};
const eventTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

const toolStatuses: Record<string,string> = {
  error:'异常', refused:'已拒绝', unavailable:'来源不可用', partial:'部分覆盖', degraded:'已降级', complete:'已采集',
};
function eventLabel(event: BusinessEvent) {
  const tool = String(event.payload.tool || '未标注');
  const name = toolNames[tool] || tool;
  switch (event.kind) {
    case 'investigation.route': return `调查路线 · ${event.payload.route === 'fast' ? '快速核对' : event.payload.route === 'insufficient' ? '缺证停止' : '继续取证'}`;
    case 'investigation.context': return `上下文整理 · ${event.payload.after_bytes} 字节`;
    case 'investigation.stopped': return '结束取证 · 汇总判断';
    case 'investigation.review': return `核对假设 · ${event.payload.count} 项`;
    case 'run.queued': return '任务已提交';
    case 'run.state_changed': return STATUS[event.payload.status as RunStatus] || String(event.payload.status);
    case 'run.cancel_requested': return '已申请取消';
    case 'operation.frozen': return '操作预览已冻结';
    case 'operation.decided': return event.payload.decision === 'approve' ? '已人工批准' : '已人工拒绝';
    case 'ticket.created': return '工单回执已保存';
    case 'action.started': return '开始执行已批准的操作';
    case 'action.finished': return '操作回执已保存';
    case 'tool.started': return `调用 · ${name}`;
    case 'tool.finished': return `${name} · ${toolStatuses[String(event.payload.status)] || '已返回'}`;
    case 'report.validation_failed': return `引用校验 · 第 ${event.payload.attempt} 次修正`;
    default: return event.kind;
  }
}

export type Verification = 'passed' | 'failed' | 'unavailable' | null;
type Phase = 'waiting' | 'active' | 'done' | 'attention' | 'stopped';
type Step = { label: string; phase: Phase };

function stepsFor(run: Run, demo: boolean, canVerify: boolean, verification: Verification) {
  const terminal = isTerminal(run.status);
  const decided = run.operation?.decision;
  const ticket = run.operation?.kind === 'create_ticket' || !!run.ticket_id;
  const receipt = run.action_receipt?.status;
  const steps: Step[] = [{ label: '已提交', phase: 'done' }];
  const collected = !!run.operation || !!run.diagnosis;
  steps.push({
    label: '诊断采集',
    phase: collected ? 'done' : terminal ? 'stopped' : run.status === 'QUEUED' ? 'waiting' : 'active',
  });
  if (demo || run.operation || run.action_receipt) {
    const approval: Step = { label: '人工审批', phase: 'waiting' };
    if (decided === 'reject') { approval.label = '已拒绝'; approval.phase = 'stopped'; }
    else if (decided === 'approve') approval.phase = 'done';
    else if (run.status === 'WAITING_APPROVAL') approval.phase = 'attention';
    steps.push(approval);
    if (decided !== 'reject') {
      const effect: Step = { label: ticket ? '工单回执' : '执行回执', phase: 'waiting' };
      if (receipt === 'SUCCEEDED' || run.ticket_id) effect.phase = 'done';
      else if (receipt === 'UNKNOWN' || receipt === 'FAILED') effect.phase = 'stopped';
      else if (decided === 'approve' && !terminal) effect.phase = 'active';
      steps.push(effect);
    }
  } else {
    steps.push({ label: '诊断报告', phase: run.diagnosis ? 'done' : terminal ? 'stopped' : 'waiting' });
  }
  if (canVerify || demo || verification) {
    const check: Step = { label: '业务复验', phase: 'waiting' };
    if (verification === 'passed') { check.label = '复验通过'; check.phase = 'done'; }
    else if (verification) { check.label = verification === 'failed' ? '复验失败' : '复验不可用'; check.phase = 'stopped'; }
    else if (terminal && canVerify) check.phase = 'attention';
    steps.push(check);
  }
  return steps;
}

interface EventsProps {
  events: BusinessEvent[];
  liveEvent: number | null;
}

export function ProgressRail({ run, demo, canVerify, verification, events, liveEvent, connection }: EventsProps & {
  run: Run; demo: boolean; canVerify: boolean; verification: Verification; connection: Connection;
}) {
  const last = events.at(-1);
  const steps = stepsFor(run, demo, canVerify, verification);
  return <section aria-label="调查进度" className={s.progress}>
    <ol className={s.path}>
      {steps.map(({ label, phase }) => <li key={label} data-phase={phase}>
        <span aria-hidden="true">
          {phase === 'done' ? <Icon name="check" size={15}/> : phase === 'stopped' ? <Icon name="close" size={14}/> : <i/>}
        </span>
        <b>{label}</b>
      </li>)}
    </ol>
    <div className={s.latest}>
      <span className={s.sync} data-state={connection}><i/>{connectionLabel[connection]}</span>
      <span aria-live="polite" aria-atomic="true">
        {last && <span key={last.event_id} data-live={last.event_id === liveEvent}>
          <time>{eventTime.format(new Date(last.created_at))}</time> {eventLabel(last)}
        </span>}
      </span>
    </div>
  </section>;
}

export function EventHistory({ events, liveEvent, compact = false }: EventsProps & { compact?: boolean }) {
  const mostRecent = events.slice(compact ? -6 : -250).reverse();
  return <section className={s.history} data-compact={compact}>
    <header><h3>{compact ? '最近事件' : '关键事件'}</h3><span>北京时间</span></header>
    {events.length === 0 && <p>正在同步任务事件…</p>}
    <ol>{mostRecent.map(event =>
      <li key={event.event_id} data-live={event.event_id === liveEvent}
        data-error={event.payload.status === 'error' || event.payload.status === 'FAILED'}>
        <time>{eventTime.format(new Date(event.created_at))}</time>
        <strong>{eventLabel(event)}</strong>
        {!compact && <code>#{event.event_id}</code>}
      </li>
    )}</ol>
    {!compact && events.length === 250 && <p>已显示最近 250 条记录。</p>}
  </section>;
}

export function DemoSidebar({ demo, events, liveEvent, verification }: EventsProps & {
  demo: DemoSession; verification: Verification;
}) {
  return <aside className={s.demoSide} aria-label="演示服务">
    <section className={s.service}>
      <h2><Icon name="route" size={19}/>{demo.project_name}</h2>
      <dl>
        <div><dt>健康接口</dt><dd data-good={demo.health_status === 200}>HTTP {demo.health_status ?? '—'}</dd></div>
        <div><dt>预期距离</dt><dd>{demo.expected_distance}</dd></div>
        <div><dt>当前距离</dt><dd data-good={demo.distance === demo.expected_distance}>{demo.distance ?? '—'}</dd></div>
      </dl>
      <p data-good={verification === 'passed'}>
        <Icon name={verification === 'passed' ? 'check' : 'pulse'} size={16}/>
        {verification === 'passed' ? '只读复验通过' : verification === 'failed' ? '业务复验未通过'
          : verification === 'unavailable' ? '无法完成业务复验' : '等待业务复验'}
      </p>
    </section>
    <EventHistory events={events} liveEvent={liveEvent} compact/>
  </aside>;
}

export function SnapshotText({ content, quote }: { content: unknown; quote: string }) {
  const raw = typeof content === 'string' ? content : JSON.stringify(content, null, 2) ?? '';
  const index = quote ? raw.indexOf(quote) : -1;
  const highlight = useRef<HTMLElement>(null);
  useEffect(() => {
    const mark = highlight.current;
    const box = mark?.parentElement;
    if (!mark || !box) return;
    box.scrollTop = mark.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop - box.clientHeight / 3;
  }, [raw, quote]);
  return <pre aria-label="证据快照原文">{index < 0 ? raw : <>
    {raw.slice(0, index)}<mark ref={highlight}>{quote}</mark>{raw.slice(index + quote.length)}
  </>}</pre>;
}

export function TaskQuestion({ question, windowLabel, compact }: { question: string; windowLabel: string; compact: boolean }) {
  const [expanded, setExpanded] = useState(false);
  return <div className={s.question}>
    <p data-folded={!expanded && compact}>{question}</p>
    <div><Icon name="clock" size={14}/>{windowLabel}
      {compact && question.length > 35 && <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? '收起问题' : '完整问题'}
      </button>}
    </div>
  </div>;
}
