import { useEffect, useState } from 'react';
import { api } from './api.ts';
import Icon from './Icon.tsx';
import type { EvidenceBatch, RetrievalConfig, Run } from './types.ts';
import s from './RunAuditPanel.module.css';

type Stage = 'lexical' | 'dense' | 'fused' | 'before_rerank' | 'after_rerank';
type Mode = 'lexical' | 'dense' | 'hybrid';
type Source = {
  doc_id?: string;
  path?: string;
  line_start?: number;
  line_end?: number;
  path_truncated?: boolean;
};
type Candidate = Source & {
  id: string;
  rank?: number;
  scores?: Record<string, number>;
};
type Trace = {
  id: number;
  status?: string;
  error_code?: string | null;
  effective_mode?: Mode;
  requested_mode?: Mode;
  latency_ms?: number;
  phase_counts?: Record<string, number>;
  stage_timings_ms?: Record<string, number>;
  config?: RetrievalConfig;
  adaptive?: NonNullable<EvidenceBatch['retrieval']>['adaptive'];
  reranker?: {
    effective?: string;
    status?: string;
    pair_count?: number;
    resident_reused?: boolean;
    queue_ms?: number;
    fallback_order?: string;
    error_code?: string | null;
    truncation?: { query_truncated?: boolean; pairs_truncated?: number; passages_truncated?: number };
  };
  candidates?: Partial<Record<Stage, Candidate[]>>;
  candidate_sources?: Record<string, Source>;
  returned_ids?: string[];
  candidate_trace_truncated?: boolean;
  audit_truncation?: { truncated?: boolean; paths_truncated?: number };
};

const modeLabel = { lexical: 'BM25 词法检索', dense: '向量检索', hybrid: '混合检索' };
const scoreLabel: Record<string, string> = { lexical: 'BM25', dense: '向量', rrf: 'RRF', cross_encoder: 'Cross-Encoder' };
const failureLabel: Record<string, string> = {
  generation_not_found: '未找到本任务的知识索引',
  embedding_unavailable: '向量不可用，已使用词法检索',
  reranker_timeout: '重排超时',
  reranker_busy: '重排模型忙碌',
  reranker_failed: '本地重排失败',
  reranker_cancelled: '已取消重排',
  not_installed: '本机未安装重排模型',
  reranker_fingerprint_mismatch: '冻结的重排模型版本与当前模型不符',
  invalid_scores: '重排分数无效',
  unsupported_retrieval_policy: '当前版本无法使用冻结的检索策略',
};
const duration = (ms?: number) => ms == null ? '—' : `${ms.toLocaleString('zh-CN', { maximumFractionDigits: 3 })} ms`;
const percent = (value: number) => value.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
const supportLabel: Record<string, string> = {
  no_candidates: '范围内没有候选片段，请检查检索范围及索引',
  no_query_terms: '缺少可匹配的查询词，请补充症状或错误代码',
  missing_identifier: '候选正文缺少查询中的完整标识符',
  below_threshold: '覆盖率不足，语义分数也未达到要求',
  lexical_support: '概念覆盖率达标',
  semantic_support: '覆盖率偏低，语义分数达标',
};
const rerankLabel: Record<string, string> = {
  clear_leader: '首位候选明显领先，跳过重排',
  single_candidate: '仅一个候选，跳过重排',
  no_query_terms: '无有效词项，跳过重排',
  ambiguous: '候选接近，尝试重排',
};

// The trial search and a frozen task should explain identical decisions identically.
export function retrievalDecision({ adaptive, reranker }: Pick<Trace, 'adaptive' | 'reranker'>) {
  if (!adaptive) return '';
  const notes = [];
  if (adaptive.filtered_chunks || !adaptive.enabled) notes.push(`按路径排除 ${adaptive.filtered_chunks} 个片段`);
  if (adaptive.enabled) {
    if (adaptive.rewritten) notes.push('已扩展词法查询');
    const rerankReason = rerankLabel[adaptive.rerank_reason];
    if (rerankReason) notes.push(rerankReason);
    if (reranker?.resident_reused != null) {
      notes.push(reranker.resident_reused ? '复用本机模型' : '首次加载本机模型');
      if (reranker.queue_ms != null) notes.push(`排队 ${duration(reranker.queue_ms)}`);
    }
    notes.push(`概念覆盖率 ${percent(adaptive.coverage)}，阈值 ${percent(adaptive.threshold)}`);
    notes.push(supportLabel[adaptive.reason] ?? adaptive.reason);
  }
  return notes.join(' · ');
}

function PhaseStrip({ trace }: { trace: Trace }) {
  const counts = trace.phase_counts ?? {};
  const times = trace.stage_timings_ms ?? {};
  const mode = trace.effective_mode;
  const reranker = trace.reranker;
  const phases: Array<{ label: string; count?: number; ms?: number }> = [];
  if (mode === 'lexical' || mode === 'hybrid') {
    phases.push({ label: 'BM25 匹配', count: counts.lexical_matches, ms: times.lexical });
  }
  if (mode === 'dense' || mode === 'hybrid') {
    phases.push({ label: '向量打分', count: counts.dense_scored, ms: times.dense });
  }
  phases.push({ label: mode === 'hybrid' ? 'RRF 融合' : '候选筛选', count: counts.fusion_candidates, ms: times.fusion });
  if (reranker?.effective === 'cross_encoder') {
    phases.push({ label: '模型重排', count: counts.rerank_candidates, ms: times.reranker });
  }
  phases.push({ label: '最终返回', count: counts.returned, ms: times.selection });
  const max = Math.max(...phases.map(phase => phase.ms ?? 0));
  return <ol aria-label="各阶段片段量和耗时" className={s.phases}>
    {phases.map(phase => <li key={phase.label}>
      <span>{phase.label}</span>
      <strong>{phase.count ?? '—'}</strong>
      <div className={s.track} aria-hidden="true">
        <div style={{ width: max && phase.ms ? `${100 * phase.ms / max}%` : '0%' }} />
      </div>
      <span>{duration(phase.ms)}</span>
    </li>)}
  </ol>;
}

function TraceWarnings({ trace }: { trace: Trace }) {
  const reranker = trace.reranker;
  const issues = [...new Set([trace.error_code, reranker?.error_code])].filter((code): code is string => !!code);
  const notes = issues.map(code => failureLabel[code] ?? code);
  if (reranker?.status === 'degraded') {
    const fallback = reranker.fallback_order;
    const name = fallback === 'rrf' ? 'RRF 融合' : fallback === 'dense' ? '向量' : fallback === 'lexical' ? 'BM25' : '候选';
    notes.push(`已沿用${name}排序`);
  } else if (trace.status === 'degraded' && !issues.length) {
    notes.push('部分检索能力已降级');
  }
  if (trace.candidate_trace_truncated || trace.audit_truncation?.truncated || trace.audit_truncation?.paths_truncated) {
    notes.push('审计记录已截断，仅展示保留的候选和来源');
  }
  const trimmed = reranker?.truncation;
  if (trimmed?.query_truncated || trimmed?.pairs_truncated || trimmed?.passages_truncated) {
    notes.push('部分重排输入已按长度限制截断');
  }
  return notes.length > 0 && <div className={s.warning}><Icon name="info" size={16} /><span>{notes.join('。')}。</span></div>;
}

function CandidateList({ trace }: { trace: Trace }) {
  const [showAll, setShowAll] = useState(false);
  const candidates = trace.candidates ?? {};
  const returned = trace.returned_ids ?? [];
  const stages: Stage[] = ['after_rerank', 'before_rerank', 'fused', 'lexical', 'dense'];
  const records = new Map<string, Candidate>();
  for (const stage of stages) {
    for (const row of candidates[stage] ?? []) {
      if (row.id && !records.has(row.id)) records.set(row.id, row);
    }
  }
  const all = [...new Set([...records.keys(), ...returned])];
  const before = new Map(candidates.before_rerank?.map(row => [row.id, row.rank]));
  const after = new Map(candidates.after_rerank?.map(row => [row.id, row.rank]));
  const reranked = trace.reranker?.effective === 'cross_encoder';
  if (!all.length) return <p className={s.muted}>本次记录中没有可查看的候选片段。</p>;
  const visible = showAll || !returned.length ? all : returned;
  return <div className={s.ranking}>
    <div className={s.row}>
      <h4>候选来源</h4>
      {all.length > returned.length && returned.length > 0 &&
        <button type="button" className={s.link} onClick={() => setShowAll(!showAll)} aria-pressed={showAll}>
          {showAll ? '仅看最终返回' : `查看全部候选（${all.length}）`}
        </button>}
    </div>
    <div className={s.columns} aria-hidden="true">
      <span>片段位置</span><span>{reranked ? '重排前 → 后' : '候选排名'}</span><span>最终排名</span>
    </div>
    <div className={s.results}>
      {visible.map(id => {
        const record = records.get(id);
        const source = trace.candidate_sources?.[id] ?? record;
        const path = source?.path || source?.doc_id || id;
        const line = source?.line_start;
        const end = source?.line_end;
        const lines = line ? `L${line}${end && end !== line ? '–' + end : ''}` : '';
        const start = before.get(id);
        const finish = after.get(id);
        const delta = start && finish ? start - finish : 0;
        const finalRank = returned.indexOf(id) + 1;
        return <details key={id} className={s.candidate}>
          <summary className={s.columns}>
            <span className={s.location}>
              <Icon name="chevron" size={14} />
              <span title={path}>{path.split('/').pop()}{source?.path_truncated && '…'}</span>
              {lines && <small>{lines}</small>}
            </span>
            {reranked
              ? <span aria-label={`重排前 ${start ?? '未知'}，重排后 ${finish ?? '未知'}`}>
                {start ?? '—'} → {finish ?? '—'}
                {delta !== 0 && <b className={delta > 0 ? s.up : s.down}>{delta > 0 ? '↑' : '↓'}{Math.abs(delta)}</b>}
              </span>
              : <span aria-label="候选排名">{start ?? finish ?? '—'}</span>}
            <span aria-label="最终排名">{finalRank ? <b className={s.finalRank}>#{finalRank}</b> : '—'}</span>
          </summary>
          <div className={s.candidateDetail}>
            <strong>{path}{source?.path_truncated && '…'} {lines}</strong>
            <code>{id}</code>
            <div className={s.scores}>
              {Object.entries(record?.scores ?? {}).map(([kind, score]) =>
                (kind !== 'rrf' || trace.effective_mode === 'hybrid') && Number.isFinite(score) &&
                <span key={kind}>{scoreLabel[kind] ?? kind} <b>{Number(score.toPrecision(5))}</b></span>)}
            </div>
          </div>
        </details>;
      })}
    </div>
  </div>;
}

function TraceReport({ trace }: { trace: Trace }) {
  const config = trace.config;
  const mode = trace.effective_mode;
  const reranker = trace.reranker;
  const decision = retrievalDecision(trace);
  return <div className={s.trace}>
    <div className={s.row}>
      <strong>{trace.status === 'unavailable' ? '检索不可用' : mode ? modeLabel[mode] : '检索记录'}</strong>
      <span className={s.duration}><Icon name="clock" size={15} />总耗时 {duration(trace.latency_ms)}</span>
    </div>
    <TraceWarnings trace={trace} />
    {trace.phase_counts && Object.keys(trace.phase_counts).length > 0 && <PhaseStrip trace={trace} />}
    <div className={s.budget}>
      {config?.candidate_n != null && <span>每路上限 <b>{config.candidate_n}</b></span>}
      {config?.rerank_top_n != null && <span>Top N <b>{config.rerank_top_n}</b></span>}
      {config?.top_k != null && <span>Top K <b>{config.top_k}</b></span>}
      {reranker?.effective === 'cross_encoder' && <span>Cross-Encoder</span>}
      {reranker?.status === 'disabled' && <span>重排未启用</span>}
      {reranker?.status === 'empty_candidates' && <span>候选为空，跳过重排</span>}
    </div>
    {decision && <div className={trace.adaptive?.abstained ? s.warning : s.muted}>
      <span><strong>{trace.adaptive?.abstained ? '证据不足，未返回知识片段' : trace.adaptive?.enabled ? '自适应检索' : '检索范围'}</strong><br />{decision}</span>
    </div>}
    <CandidateList trace={trace} />
    <details className={s.raw}>
      <summary>本次检索原始记录</summary>
      <pre>{JSON.stringify(trace, null, 2)}</pre>
    </details>
  </div>;
}

function AuditContent({ run }: { run: Run }) {
  const [traces, setTraces] = useState<Trace[]>([]);
  const [cloud, setCloud] = useState<Record<string, unknown>[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const policy = run.request.cloud_policy;
  useEffect(() => {
    let active = true;
    setBusy(true);
    void Promise.allSettled([api.retrievalTrace(run.id), api.cloudAudit(run.id)]).then(([retrieval, egress]) => {
      if (!active) return;
      const failures = [];
      if (retrieval.status === 'fulfilled' && Array.isArray(retrieval.value)) setTraces(retrieval.value as Trace[]);
      else failures.push('检索记录');
      if (egress.status === 'fulfilled' && Array.isArray(egress.value?.items)) setCloud(egress.value.items);
      else failures.push('发送记录');
      setError(failures.length ? `${failures.join('、')}读取失败，请刷新重试。` : '');
      setBusy(false);
    });
    return () => { active = false; };
  }, [run.id, run.status, run.tool_calls, run.usage.model_calls, reload]);

  const current = traces.find(trace => trace.id === selected) ?? traces.at(-1);
  const allowed = cloud.filter(item => item.decision === 'allowed').length;
  const denied = cloud.filter(item => item.decision === 'denied').length;
  return <>
    <div className={s.header}>
      <h3>检索与发送记录</h3>
      {traces.length > 1 && <select aria-label="选择检索记录" value={current?.id} onChange={event => setSelected(Number(event.target.value))}>
        {traces.map((trace, index) => <option key={trace.id} value={trace.id}>第 {index + 1} 次检索</option>)}
      </select>}
      <button className={s.refresh} type="button" disabled={busy} onClick={() => setReload(value => value + 1)}>
        <Icon name="refresh" size={15} />刷新
      </button>
    </div>
    {error && <div className={s.warning} role="alert">{error}</div>}
    {current ? <TraceReport key={current.id} trace={current} /> :
      <p className={s.muted} role="status">{busy ? '正在读取本机执行记录…' : '当前任务还没有可展示的检索记录。'}</p>}
    <details className={s.raw}>
      <summary>云端发送策略检查
        {cloud.length > 0 && <span>允许 {allowed} 次 · 拒绝 {denied} 次</span>}
      </summary>
      <p className={s.muted}>{cloud.length ? '记录显示本机策略检查结果，实际送达情况以服务商记录为准。' : '尚无可查看的发送策略记录。'}</p>
      {cloud.length > 0 && <pre>{JSON.stringify(cloud, null, 2)}</pre>}
    </details>
    <details className={s.raw}>
      <summary>本任务冻结的检索与数据规则</summary>
      <pre>{JSON.stringify({
        retrieval: run.request.retrieval_config || '旧任务 · 保留原检索策略',
        mode: run.request.retrieval_mode,
        generation: run.request.knowledge_generation,
        cloud_policy: policy ? { ...policy, redact_literals: `${policy.redact_literals.length} 项（隐藏字词）` } : '旧任务 · 使用原项目规则',
      }, null, 2)}</pre>
    </details>
  </>;
}

export default function RunAuditPanel({ run, initiallyOpen = false }: { run: Run; initiallyOpen?: boolean }) {
  const [open, setOpen] = useState(initiallyOpen);
  return <section className={s.panel} aria-label="检索与发送记录">
    {!initiallyOpen && <button className={s.toggle} type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
      检索与发送记录<Icon name="chevron" size={16} />
    </button>}
    {open && <AuditContent key={run.id} run={run} />}
  </section>;
}
