import { useEffect, useState } from 'react';
import Icon from './Icon.tsx';
import type { Run } from './types.ts';
import s from './EvaluationCenter.module.css';

type Strategy = 'fixed' | 'agent' | 'adaptive';
type Step = {
  kind: string; elapsed_ms: number; tool?: string; status?: string;
  before_bytes?: number; after_bytes?: number; duration_ms?: number; count?: number; flagged?: number;
};
type Group = {
  strategy: Strategy | 'legacy'; profile: number | null; retrieval: string | null;
  trials: number; succeeded: number; config: string; annotated: number; confirmed: number;
  attempted: number; verified: number; tool_calls: number; active_p95_s: number;
  unknown_usage_calls: number; cost_per_success_cny: number | null; active_p50_s: number;
  execution: string; model_calls: number; known_tokens: number;
};
interface Review {
  revision: number; trace: Step[]; truncated: boolean; findings: string[];
  operator: { diagnosis: string; recovery: string; revision: number } | null;
  evidence: { references: number; matched: number; checks: number; business_ok: boolean | null };
  groups: Group[]; trial_limit: number;
}
interface Benchmark {
  dataset: string; dataset_sha256: string; code_sha256: string;
  repeatability: { repeats: number; consistent: number; comparisons: number };
  gate: { passed: boolean; failed_ids: string[]; controls_ok: boolean };
  summaries: { strategy: Strategy; correct: number; total: number; errors: number;
    premature_fast: number; planned_checks: number }[];
  claim_score: { correct: number; total: number; false_positives: number; false_negatives: number; errors: number };
  routes: { id: string; title: string; signals: Record<string, boolean | null>; expected: string;
    trials: Record<Strategy, { actual: string; reason: string; passed: boolean }> }[];
  claims: { id: string; kind: string; text: string; quotes: string[]; expected_flag: boolean;
    flagged: boolean | null; passed: boolean }[];
}
const labels: Record<string, string> = {
  fixed: '固定收集', agent: '全程 Agent', adaptive: '自适应', legacy: '旧版',
  fast: '快速判断', investigate: '深入调查', insufficient: '证据不足', error: '异常',
  confirmed: '支持诊断', rejected: '否定诊断', inconclusive: '无法确认',
  verified: '已核对恢复', failed: '未恢复', not_attempted: '未尝试恢复',
  SUCCEEDED: '完成', FAILED: '失败', CANCELLED: '已取消', RUNNING: '执行中',
  WAITING_APPROVAL: '等待批准', UNKNOWN: '结果未知', approve: '批准', reject: '拒绝',
  unavailable: '不可用', partial: '部分返回', ok: '正常',
  complete: '完整返回', refused: '已拒绝调用', degraded: '降级返回',
  success: '已返回', 'run.queued': '任务入队', 'run.state_changed': '状态变更',
  'run.cancel_requested': '申请取消', 'tool.started': '开始调用', 'tool.finished': '工具返回',
  'ticket.created': '交接工单已保存', 'action.started': '开始执行', 'action.finished': '操作回执',
  'operation.frozen': '冻结操作预览', 'operation.decided': '审批决定',
  'report.validation_failed': '报告未通过校验', 'investigation.route': '诊断路由',
  'investigation.context': '上下文整理', 'investigation.review': '结论核对',
  'investigation.stopped': '停止补查', get_service_evidence: '服务证据',
  inspect_project: '项目概况', run_business_probe: '业务探针', search_knowledge: '检索手册',
  search_project: '搜索项目', get_metric_history: '历史指标', read_project_file: '读取文件',
  propose_service_action: '申请服务变更', create_ticket: '申请工单',
  hybrid: '混合', lexical: '词法', dense: '向量',
  scripted: '脚本模型', runtime: '运行时模型', other: '其他账本', unrecorded: '无模型账本',
  recall_snapshot: '回读快照',
  health_ok: '健康检查', business_ok: '业务断言', process_running: '进程存活',
  performance: '性能问题', action_requested: '申请操作', exhausted: '无法补查', conflict: '证据冲突',
  missing_evidence: '仍有证据缺口', operation_review: '需核对操作依据',
  additional_sources: '需核对更多来源',
  conflicting_observations: '观测冲突', compare_baseline: '需比较性能基线',
  scoped_checks_passed: '登记的检查通过', target_stopped: '目标停止',
  business_failure: '业务请求异常', evidence_budget: '取证额度或数据源已耗尽',
  fixed_collection: '固定取证', agent_selected: '始终交由 Agent 调查', repeated_tool: '重复调用', budget: '预算限制',
};
const issues: Record<string, string> = {
  budget: '调用预算或输入超限', step_limit: '图执行步数触顶', rate_limit: '请求受限',
  model_connection: '模型连接或认证失败', validation: '结构或字段校验失败',
  timeout: '执行超时', conflict: '版本或操作冲突', workflow: '工作流执行失败',
  tool: '工具调用异常或被拒绝', collection: '部分取证不可用或已降级',
  repair: '曾触发报告修正', claim: '断言存在待核对项',
  citation: '报告引用无法全部定位', unsettled: '仍有用量未核账',
  missing_approval: '写入记录缺少对应批准', effect: '操作失败或回执未知',
  probe: '最近业务复验未通过', unavailable: '最近业务复验不可用',
  rejected: '人工核对否定了诊断', stale_assessment: '已登记恢复，但最近复验未通过',
  recheck_assessment: '人工记录为未恢复，但最近复验已通过，请重新核对',
};

async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(path, { signal, cache: 'no-store' });
  if (!response.ok) throw Error('Could not load evaluation');
  return response.json();
}

function eventText(step: Step) {
  const parts = [labels[step.kind] || '其他事件', step.tool && labels[step.tool],
    step.status && labels[step.status]];
  if (step.duration_ms != null) parts.push(step.duration_ms.toFixed(1) + ' ms');
  if (step.before_bytes != null && step.after_bytes != null)
    parts.push(step.before_bytes + ' → ' + step.after_bytes + ' B');
  if (step.flagged != null) parts.push('待核对 ' + step.flagged + ' 项');
  return parts.filter(Boolean).join(' · ');
}

function Playback({ trace }: { trace: Step[] }) {
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const end = trace.length - 1;
  useEffect(() => {
    if (!playing) return;
    if (index >= end) { setPlaying(false); return; }
    const timer = window.setTimeout(() => setIndex(index + 1), 900);
    return () => window.clearTimeout(timer);
  }, [index, playing, end]);
  if (!trace.length) return <p className={s.note}>暂无可回放事件。</p>;
  const seek = (value: number) => { setPlaying(false); setIndex(value); };
  const start = Math.max(0, Math.min(index - 1, end - 2));
  return <div className={s.player}>
    <div className={s.title}>
      <strong>执行轨迹</strong><span>{index + 1} / {trace.length}</span>
      <button className={s.button} disabled={end === 0} onClick={() => {
        if (index === end) setIndex(0);
        setPlaying(!playing);
      }}><Icon name={playing ? 'clock' : 'play'} size={14}/>{playing ? '暂停' : '回放'}</button>
    </div>
    <input type="range" aria-label="回放位置" min={0} max={end} value={index}
      onChange={event => seek(Number(event.target.value))}/>
    <ol>{trace.slice(start, start + 3).map((step, i) =>
      <li key={start + i}>
        <button type="button" onClick={() => seek(start + i)} aria-current={index === start + i ? 'step' : undefined}>
          <time>+{(step.elapsed_ms / 1000).toFixed(2)} s</time><span>{eventText(step)}</span>
        </button>
      </li>)}</ol>
    <div className={s.controls}>
      <button className={s.button} disabled={index === 0} onClick={() => seek(index - 1)}>上一步</button>
      <button className={s.button} disabled={index === end} onClick={() => seek(index + 1)}>下一步</button>
      <span>等间隔回放，不执行工具</span>
    </div>
  </div>;
}

function History({ review }: { review: Review }) {
  return <details className={s.details}>
    <summary>同项目历史对照 · {review.groups.length} 组</summary>
    <p className={s.note}>同项目版本及模式下最近 {review.trial_limit} 条已结束任务，按策略、模型与检索等配置分组。样本未经随机分配，包含取消与失败。</p>
    {review.groups.length === 0 && <p className={s.note}>尚无已结束任务。</p>}
    {review.groups.map((g, i) => <div key={i} className={s.group}>
      <strong>{labels[g.strategy]} · {labels[g.execution]}{g.profile ? ' v' + g.profile : ''} · {g.retrieval ? labels[g.retrieval] : '默认检索'}</strong>
      <span>配置 {g.config} · 工作流完成 {g.succeeded}/{g.trials} · 工具调用 {g.tool_calls} 次</span>
      <span>活跃时长 P50 / P95　{g.active_p50_s.toFixed(2)} / {g.active_p95_s.toFixed(2)} s</span>
      <span>模型调用 {g.model_calls} 次 · 已核账 {g.known_tokens} tokens · 每个完成任务的平均费用 {g.cost_per_success_cny == null
        ? g.unknown_usage_calls ? '未核账' : '暂无' : '¥' + g.cost_per_success_cny.toFixed(5)}</span>
      <span>人工支持诊断 {g.confirmed}/{g.annotated} 条标注 · 人工登记恢复 {g.verified}/{g.attempted} 次尝试</span>
    </div>)}
    <p className={s.note}>费用按组内全部已知费用除以完成数计算。恢复统计采用人工标注，后续探针结果不会自动改写标注。</p>
  </details>;
}

function TaskReview({ run }: { run: Run }) {
  const [review, setReview] = useState<Review | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setFailed(false);
    setReview(null);
    void read<Review>('/api/runs/' + encodeURIComponent(run.id) + '/evaluation', controller.signal)
      .then(value => { if (!controller.signal.aborted) setReview(value); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [run.id, run.revision, attempt]);
  const proof = review?.evidence;
  const outcome = review?.operator;
  return <section className={s.panel} aria-label="任务评测">
    <header className={s.title}>
      <h3>任务评测</h3>
      <button className={s.button} onClick={() => setAttempt(n => n + 1)}>
        <Icon name="refresh" size={14}/>刷新记录
      </button>
    </header>
    {failed ? <p className={s.warning} role="alert">无法读取本次执行记录，请重试。</p> : !review || !proof
      ? <p className={s.note}>正在读取本机记录…</p> : <>
      <div className={s.metrics}>
        <div><span>可定位引用</span><strong>{proof.references ? proof.matched + '/' + proof.references : '—'}</strong></div>
        <div><span>业务复验</span><strong>{!proof.checks ? '未复验' : proof.business_ok === null ? '不可用' : proof.business_ok ? '通过' : '未通过'}</strong></div>
        <div><span>模型 / 工具</span><strong>{run.usage.model_calls} / {run.tool_calls}</strong></div>
        <div><span>已知估算费</span><strong>¥{run.usage.known_cost_cny.toFixed(4)}</strong></div>
      </div>
      <p className={s.note}>{outcome ? '人工核对 v' + outcome.revision + ' · ' + labels[outcome.diagnosis] + ' · ' + labels[outcome.recovery]
        : '暂无人工核对'}。引用命中仅证明原文可定位。</p>
      {review.findings.length > 0 && <div className={s.warning}>
        <strong>需关注</strong>　{review.findings.map(key => issues[key]).join('、')}
      </div>}
      <Playback key={review.revision} trace={review.trace}/>
      {review.truncated && <p className={s.warning}>回放仅含最早的 {review.trace.length} 条事件，后续异常可能未收录。</p>}
      <History review={review}/>
    </>}
  </section>;
}

function save(report: Benchmark) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = 'incidentdesk-policy-comparison.json';
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function Regression() {
  const [report, setReport] = useState<Benchmark | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  const [strategy, setStrategy] = useState<Strategy>('adaptive');
  const [misses, setMisses] = useState(false);
  const busy = attempt > 0 && !report && !failed;
  useEffect(() => {
    if (!attempt) return;
    const controller = new AbortController();
    void read<Benchmark>('/api/evaluations/benchmark', controller.signal)
      .then(value => { if (!controller.signal.aborted) setReport(value); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [attempt]);
  const claim = report?.claim_score;
  const rows = report?.routes.filter(r => !misses || !r.trials[strategy].passed) || [];
  return <section className={s.panel} aria-label="离线策略对照">
    <header className={s.title}><h3>离线策略对照</h3>
      <button className={s.primary} disabled={busy} onClick={() => {
        setReport(null); setFailed(false); setAttempt(n => n + 1);
      }}><Icon name="play" size={15}/>{busy ? '评测中…' : report ? '重新评测' : '运行离线评测'}</button>
    </header>
    <p className={s.note}>对同一批合成案例运行三种路由策略及断言检查。仅验证规则，不调用模型或工具，不代表真实诊断准确率。</p>
    {failed && <p className={s.warning} role="alert">未能完成评测，请检查数据版本与完整性。</p>}
    {report && claim && <>
      <div className={s.gate} data-pass={report.gate.passed} role="status">
        <Icon name={report.gate.passed ? 'check' : 'warning'} size={17}/>
        {report.gate.passed ? '回归门禁通过' : '回归门禁未通过'} · {report.dataset}
        {!report.gate.controls_ok && ' · 对照策略异常'}
        {report.gate.failed_ids.length > 0 && ' · ' + report.gate.failed_ids.join('、')}
      </div>
      <div className={s.table}><table>
        <thead><tr><th>策略</th><th>符合预期</th><th>过早快判</th><th>计划补查</th></tr></thead>
        <tbody>{report.summaries.map(row => <tr key={row.strategy}>
          <th>{labels[row.strategy]}</th><td>{row.correct}/{row.total}</td>
          <td>{row.premature_fast}</td><td>{row.errors ? '未完成' : row.planned_checks}</td>
        </tr>)}</tbody>
      </table></div>
      <p className={s.note}>门禁要求自适应路由和断言全部命中，且对照策略行为未改变。计划补查为建议条目总数。</p>
      <p className={s.note}>重复 {report.repeatability.repeats} 次后，{report.repeatability.consistent}/{report.repeatability.comparisons} 组结果一致。重复执行不增加独立样本数。</p>
      <details className={s.details}>
        <summary>路由明细 · {report.routes.length} 个案例</summary>
        <div className={s.controls}>
          <select aria-label="对照策略" value={strategy} onChange={e => setStrategy(e.target.value as Strategy)}>
            {report.summaries.map(r => <option key={r.strategy} value={r.strategy}>{labels[r.strategy]}</option>)}
          </select>
          <label><input type="checkbox" checked={misses} onChange={e => setMisses(e.target.checked)}/> 仅看不一致</label>
        </div>
        {rows.length === 0 && <p className={s.note}>该策略的所有路由都符合预期。</p>}
        {rows.map(({ id, signals, title, expected, trials }) => <div key={id} className={s.group} data-pass={trials[strategy].passed}>
          <strong>{id}　{title}</strong>
          <span>{Object.entries(signals).map(([k, v]) => labels[k] + (v === null ? '未知' :
            ['health_ok', 'business_ok'].includes(k) ? (v ? '通过' : '未通过') : (v ? ' ✓' : ' ✕'))).join(' · ') || '暂无观测'}</span>
          <span>预期 {labels[expected]}　实际 {labels[trials[strategy].actual]} · {labels[trials[strategy].reason] || '路由异常'}</span>
        </div>)}
      </details>
      <details className={s.details}>
        <summary>断言检查 · {claim.correct}/{claim.total} 符合预期</summary>
        <p className={s.note}>误报 {claim.false_positives} · 漏报 {claim.false_negatives} · 执行异常 {claim.errors}</p>
        {report.claims.map(c => <div key={c.id} className={s.group} data-pass={c.passed}>
          <strong>{c.id}　{c.text}</strong>
          <span>引文　{c.quotes.join(' · ')}</span>
          <span>{c.kind} · 预期{c.expected_flag ? '提示' : '通过'} · 实际{c.flagged === null ? '异常' : c.flagged ? '提示' : '通过'}</span>
        </div>)}
      </details>
      <div className={s.controls}>
        <span title={report.dataset_sha256}>数据 {report.dataset_sha256.slice(0, 8)}</span>
        <span title={report.code_sha256}>策略 {report.code_sha256.slice(0, 8)}</span>
        <button className={s.button} onClick={() => save(report)}>下载对照报告</button>
      </div>
    </>}
  </section>;
}

export default function EvaluationCenter({ run }: { run: Run }) {
  return <div>
    <TaskReview key={run.id} run={run}/>
    <Regression/>
  </div>;
}
