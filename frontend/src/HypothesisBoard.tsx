import { useEffect, useState } from 'react';
import type { ReactNode } from 'react';
import { request } from './api.ts';
import type { Run, Reference, Outcome } from './types.ts';
import Icon from './Icon.tsx';
import ui from './App.module.css';
import s from './HypothesisBoard.module.css';

const labels = {
  supported: '有证据支持', weakened: '存在反证', conflict: '正反证据并存',
  mismatch: '细节待核对', insufficient: '缺少运行证据', unlinked: '未逐条关联',
};
const reasons: Record<string, string> = {
  additional_sources: '需要核对更多来源',
  operation_review: '需核实处置前提', conflicting_observations: '观测冲突或时间范围不同',
  compare_baseline: '需比较历史基线', scoped_checks_passed: '健康和登记业务均通过', target_stopped: '进程停止且健康检查失败',
  missing_evidence: '需要补充观测', evidence_budget: '剩余预算只够提交结论', agent_selected: '取证顺序由模型决定',
  fixed_collection: '按技能清单取证', business_failure: '健康正常，业务异常', repeated_tool: '连续重复取证', budget: '达到预算边界',
};
const routes = {fast: '快速出报告', investigate: '深入排查', insufficient: '带缺口结束'};
interface Board {
  plan: {route: keyof typeof routes; reason: string; goal: string; skill_title: string; skill_version: string; next_checks: string[]};
  branches: {label: string; status: keyof typeof labels; check: string}[];
  claims: {hypothesis: number; status: keyof typeof labels; flags: string[]; support: number[]; against: number[]; next_check: string}[];
  summary_flags: string[];
  events: {kind: string; reason?: string; before_bytes?: number; after_bytes?: number; memories?: number}[];
}
interface Memory {run_id: string; revision: number; expires_at: string; note: string}
const path = (id: string) => '/api/runs/' + encodeURIComponent(id);
const problem = (e: unknown) => e instanceof Error ? e.message : '请求失败，请重新打开核对。';

function ReviewedCases({run}: {run: Run}) {
  const [cases, setCases] = useState<Memory[]>([]);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [note, setNote] = useState('');
  const [days, setDays] = useState('30');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [removing, setRemoving] = useState('');
  const [revision, reload] = useState(0);
  const url = path(run.id);
  useEffect(() => {
    const controller = new AbortController();
    const options = {signal: controller.signal};
    setError(''); setOutcome(null);
    void Promise.all([request<{items: Memory[]}>(url+'/memories', options),
      request<{outcome: Outcome | null}>(url+'/outcome', options)]).then(([items, review]) => {
        if (!controller.signal.aborted) { setCases(items.items); setOutcome(review.outcome); }
      }).catch(e => { if (!controller.signal.aborted) setError(problem(e)); });
    return () => controller.abort();
  }, [url, run.status, revision]);
  async function change(id?: string) {
    if (busy || (!id && !outcome)) return;
    setBusy(true); setError(''); setNotice('');
    try {
      await request(path(id || run.id) + '/memories', id ? {method:'DELETE'} : {
        method:'POST',body:JSON.stringify({note:note.trim(), days:Number(days), revision:outcome?.revision}),
      });
      setRemoving(''); if (!id) setNote(''); reload(value => value+1);
      setNotice(id ? '已撤销。后续任务不会再召回这条笔记。' : '已保存到本项目的审核经验。');
    } catch (e) { setError(problem(e)); } finally { setBusy(false); }
  }
  return <section className={s.card}>
    <header><h3><Icon name="history"/>已审核经验</h3><span>项目 v{run.request.project_version} · {cases.length} 条</span></header>
    <p>仅在新任务明确勾选后才会发给模型。请删除敏感信息，保留现象、判断依据和复验方法。</p>
    {cases.map(item => <article className={s.memory} key={item.run_id}>
      <div><span>#{item.run_id.slice(0,8)} · 复核 v{item.revision} · {new Date(item.expires_at).toLocaleDateString('zh-CN')} 到期</span>
        {removing === item.run_id ? <><button className={ui.textButton} disabled={busy} onClick={() => void change(item.run_id)}>确认撤销</button>
          <button className={ui.textButton} onClick={() => setRemoving('')}>取消</button></> :
          <button className={ui.textButton} disabled={busy} onClick={() => setRemoving(item.run_id)}>撤销</button>}</div>
      <p>{item.note}</p>
    </article>)}
    {outcome?.diagnosis_assessment === 'confirmed' && outcome.recovery_assessment === 'verified' ?
      <form className={ui.form} onSubmit={e => {e.preventDefault(); void change();}}>
        <label>审核笔记<textarea value={note} rows={3} required minLength={5} maxLength={400} onChange={e => setNote(e.target.value)}/></label>
        <div className={s.row}><label>有效期<select value={days} onChange={e => setDays(e.target.value)}>{[7,30,90].map(n => <option key={n} value={n}>{n} 天</option>)}</select></label>
          <button className={ui.primaryButton} disabled={busy || note.trim().length < 5}>{cases.some(i=>i.run_id===run.id)?'审核并替换本次经验':'审核并保存经验'}</button></div>
      </form> : <p className={s.note}>在「诊断与处置」中确认诊断，并引用最新通过的业务复验后，才能保存本次经验。</p>}
    {notice && <p role="status">{notice}</p>}{error && <p className={ui.inlineError} role="alert">{error}</p>}
  </section>;
}

export default function HypothesisBoard({run, demo, eventId, referenceButton}: {
  run: Run; demo: boolean; eventId?: number; referenceButton: (reference: Reference, index: number) => ReactNode;
}) {
  const [data, setData] = useState<Board>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    void request<Board>(path(run.id)+'/investigation', {signal:controller.signal}).then(value => {
      if (!controller.signal.aborted) { setData(value); setError(''); }
    }).catch(e => { if (!controller.signal.aborted) setError(problem(e)); });
    return () => controller.abort();
  }, [run.id, run.status, eventId, run.tool_calls]);
  if (error) return <div className={ui.inlineError} role="alert">{error}</div>;
  if (!data) return <p role="status">正在核对本次取证…</p>;
  const {plan, claims, branches, events} = data;
  const context = events.filter(e => e.kind === 'investigation.context');
  const stop = events.filter(e => e.kind === 'investigation.stopped').at(-1)?.reason;
  const strategy = run.request.strategy || 'agent';
  const cites = (refs: Reference[], indexes: number[], label: string) => indexes.length > 0 &&
    <div className={s.refs}><span>{label}</span>{indexes.map((i,j) => refs[i] && referenceButton(refs[i],j))}</div>;
  return <div className={s.board}>
    <section className={s.card}>
      <header><h3><Icon name="route"/>取证路径</h3><span>{demo ? '离线脚本' : {agent:'自主 Agent',fixed:'固定采集',adaptive:'自适应诊断'}[strategy]} · {run.request.action_scope === 'read_only' ? '只读' : '处置需审批'}</span></header>
      <div className={s.banner}>
        <strong>{plan.skill_title} · v{plan.skill_version}</strong>
        <p>{plan.goal}</p>
        <div>{demo ? '按演示脚本取证' : strategy === 'agent' ? '自主取证' : routes[plan.route]}
          {!demo && <> · {reasons[plan.reason] || plan.reason}</>}
          {stop && stop !== plan.reason && <> · 已停止追加取证（{reasons[stop] || stop}）</>}</div>
      </div>
      <div className={s.branches}>{branches.map(b => <article key={b.label}>
        <span className={s.tag} data-status={b.status}>{labels[b.status]}</span><h4>{b.label}</h4><p>{b.check}</p>
      </article>)}</div>
      <p>以上判断来自诊断时的快照。处置后的业务复验单独记录。</p>
      {!!context.length && <details><summary>上下文用量 · {context[0].memories ?? 0} 条历史提示</summary>
        {context.map((c,i) => <p key={i}>{i===0?'预采集':'工具结果'} · {c.before_bytes} → {c.after_bytes} 字节</p>)}</details>}
    </section>
    <section className={s.card}>
      <header><h3><Icon name="evidence"/>逐条核对假设</h3><span>{claims.length} 项</span></header>
      <p>点击引用核对原文。检查覆盖引文、数值、单位与部分实例标识，因果关系仍需人工判断。</p>
      {!!data.summary_flags.length && <p className={s.warn}>摘要中未匹配的细节 · {data.summary_flags.join('、')}</p>}
      {!claims.length && <p className={s.note}>{run.diagnosis ? '报告没有提出可核对的假设。' : '任务尚未生成诊断报告。'}</p>}
      {claims.map(c => <article className={s.claim} key={c.hypothesis}>
        <span className={s.tag} data-status={c.status}>{labels[c.status]}</span>
        <h4>{run.diagnosis?.hypotheses[c.hypothesis]}</h4>
        {cites(run.diagnosis?.supporting_evidence || [],c.support,'支持')}
        {cites(run.diagnosis?.contradicting_evidence || [],c.against,'反证')}
        {!!c.flags.length && <p className={s.warn}>引文中未匹配 · {c.flags.join('、')}</p>}
        <p>下一步 · {c.next_check}</p>
      </article>)}
    </section>
    {!demo && <ReviewedCases run={run}/>}
  </div>;
}
