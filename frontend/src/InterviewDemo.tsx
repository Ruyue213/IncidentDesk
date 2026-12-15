import { useRef, useState } from 'react';
import { api } from './api.ts';
import { readStore, removeStore, writeStore } from './state.ts';
import type { DemoSession, Run, RunInput } from './types.ts';
import Icon from './Icon.tsx';
import s from './InterviewDemo.module.css';

const steps = [
  { icon: 'search', title: '采集与诊断', text: '查看健康状态、查询结果和排障手册。' },
  { icon: 'shield', title: '核对与审批', text: '核对原文和配置差异，决定是否执行。' },
  { icon: 'pulse', title: '验证业务恢复', text: '重新执行相同请求，保存业务核对结果。' },
] as const;

function RouteDiagram({ demo }: { demo: DemoSession }) {
  return <div className={s.diagram} aria-label="同节点距离查询示意图">
    <div className={s.diagramTop}><span>查询路径示意</span><code>POST /query</code></div>
    <svg viewBox="0 0 420 235" fill="none" aria-hidden="true">
      <g className={s.edges}>
        <path d="M-4 56 78 94 143 31 215 139 78 94 38 181 144 220 215 139 316 192 380 125 304 54 215 139 380 125 450 183M78 94l66 126M143 31l161 23 44-72M38 181l-60 36M316 192l12 65M380 125l52-59M78 94 39-9M143 31l14-45"/>
        <path d="M0 129 78 94M304 54l12 138M215 139l17 109"/>
      </g>
      {[[78,94],[143,31],[38,181],[144,220],[316,192],[380,125],[304,54]].map(([x,y]) =>
        <g key={x} transform={`translate(${x} ${y})`}><circle r="10" fill="#183f43" stroke="#477278"/><circle r="3.5" fill="#85bdb5"/></g>)}
      <path d="M197 117C127 29 303 3 232 116" stroke="#d5cc8b" strokeWidth="2" strokeDasharray="5 6" />
      <path className={s.packet} d="M197 117C127 29 303 3 232 116" stroke="#ffe0a0" strokeWidth="4" strokeLinecap="round" />
      <path d="m230 104 1 13 12-5" stroke="#ffe0a0" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
      <circle className={s.wave} cx="215" cy="139" r="36" stroke="#6ddbc2"/>
      <circle cx="215" cy="139" r="33" fill="#164845" stroke="#59cbb3" strokeWidth="1.5"/>
      <circle cx="215" cy="139" r="25" fill="#bdf2e3"/>
      <text x="215" y="146" fontSize="22" fontWeight="650" fill="#104541" textAnchor="middle">1</text>
      <text x="215" y="199" fontSize="13" fill="#bfdbd8" textAnchor="middle">起点与终点</text>
    </svg>
    <div className={s.diagramBottom}><code>dist(1, 1)</code><span>→</span><strong>{demo.distance ?? '未知'}</strong></div>
  </div>;
}

export function DemoStart({ demo, ready, onSubmitted }: {
  demo: DemoSession; ready: boolean; onSubmitted: (run: Run) => void;
}) {
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const intent = useRef<RunInput | null>(null);
  async function start() {
    if (sending) return;
    setSending(true); setError('');
    const key = `demo-${demo.session_id}`;
    const saved = readStore<RunInput>(localStorage, key);
    const end = new Date();
    const body = intent.current ?? saved ?? {
      mode: 'live', question: demo.question, service_id: demo.project_id,
      start: new Date(end.getTime() - 30 * 60 * 1000).toISOString(), end: end.toISOString(),
    };
    intent.current = body;
    writeStore(localStorage, key, body);
    try {
      const created = await api.submit(body, key);
      removeStore(localStorage, key);
      onSubmitted(created);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '提交未确认，可保留本次请求重试。');
      setSending(false);
    }
  }
  return <main className={s.start}>
    <div className={s.path}><Icon name="route" size={17} />{demo.project_name}<span>/</span>图查询服务</div>
    <div className={s.hero}>
      <div className={s.copy}>
        <div className={s.signal} data-normal={demo.business_ok === true}>
          <Icon name={demo.business_ok ? 'check' : 'warning'} size={16}/>
          {demo.business_ok === null ? '待检查' : demo.business_ok ? '业务检查通过' : '业务断言失败'}
        </div>
        <h1>同一节点，距离为何{demo.distance === null ? '未知' : `是 ${demo.distance}`}？</h1>
        <p>从节点 1 回到自身，最短距离应为 {demo.expected_distance}。核对服务状态和查询结果，找出原因并验证修复。</p>
        <dl className={s.measurements}>
          <div><dt>健康检查</dt><dd data-good={demo.health_status === 200}>HTTP {demo.health_status ?? '—'}</dd></div>
          <div><dt>预期距离</dt><dd>{demo.expected_distance}</dd></div>
          <div><dt>实际距离</dt><dd data-good={demo.business_ok === true}>{demo.distance ?? '—'}</dd></div>
        </dl>
        <div className={s.launch}>
          <button className={s.startButton} disabled={sending || !ready} onClick={() => { void start(); }}>
            <Icon name="play" size={19}/>{sending ? '正在提交…' : ready ? '开始诊断' : '等待后台就绪'}
          </button>
          <span><Icon name="clock" size={15}/>约 2–3 分钟</span>
        </div>
        {error && <p role="alert">{error}</p>}
      </div>
      <RouteDiagram demo={demo}/>
    </div>
    <ol className={s.steps}>
      {steps.map(({ icon, title, text }) => <li key={title}><i><Icon name={icon} size={22}/></i><div><h2>{title}</h2><p>{text}</p></div></li>)}
    </ol>
    <p className={s.disclaimer}><Icon name="shield" size={16}/>隔离的本地服务 · 离线脚本模型 · 仅操作本次演示配置</p>
  </main>;
}

export function DemoReset({ demo, disabled, runId }: { demo: DemoSession; disabled: boolean; runId: string | null }) {
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState('');
  const resettingRef = useRef(false);
  async function reset() {
    if (resettingRef.current) return;
    resettingRef.current = true; setResetting(true); setError('');
    try {
      const next = await api.resetDemo(demo.session_id);
      if (!next.enabled || next.session_id === demo.session_id) throw new Error('复位尚未完成，请刷新检查。');
      removeStore(localStorage, `demo-${demo.session_id}`);
      if (runId) removeStore(localStorage, `incidentdesk.events.${runId}`);
      window.location.reload();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '复位未确认，请刷新页面。');
      resettingRef.current = false; setResetting(false);
    }
  }
  return <>
    <button type="button" title="恢复初始故障并开始新一轮演示" className={s.reset} disabled={resetting || disabled} onClick={() => { void reset(); }}>
      <Icon name="refresh" size={16}/>{resetting ? '正在复位…' : '复位演示'}
    </button>
    {error && <div role="alert" className={s.resetError}>{error}<button onClick={() => window.location.reload()}>刷新</button></div>}
  </>;
}
