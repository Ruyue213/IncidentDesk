import { useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api.ts';
import Icon from './Icon.tsx';
import type { EvidenceSnapshot, Outcome, OutcomeAggregate, OutcomeInput, Reference, Run } from './types.ts';
import s from './Recovery.module.css';

type VerificationState = 'passed' | 'failed' | 'unavailable' | null;
type PendingAction = 'save' | 'verify' | 'aggregate' | null;
type ProbeData = {
  outcome?: string;
  business_ok?: boolean;
  http_status?: number | null;
  elapsed_ms?: number;
  response?: { distance?: number } | null;
  request?: { method?: string; path?: string };
};

function probeText(item: EvidenceSnapshot) {
  return typeof item.content === 'string' ? item.content : JSON.stringify(item.content) || '';
}

function readProbe(item: EvidenceSnapshot | undefined) {
  if (!item) return null;
  try {
    const value = JSON.parse(probeText(item));
    return value && typeof value === 'object' ? value as ProbeData : null;
  } catch {
    return null;
  }
}

function verificationState(item: EvidenceSnapshot | undefined, probe: ProbeData | null): VerificationState {
  if (!item) return null;
  if (probe?.outcome === 'unavailable' || probe?.http_status === null) return 'unavailable';
  const ok = item.provenance?.business_ok ?? probe?.business_ok;
  return ok === true ? 'passed' : ok === false ? 'failed' : 'unavailable';
}

function probeReference(item: EvidenceSnapshot): Reference {
  const content = probeText(item);
  const quote = content.match(/"business_ok"\s*:\s*(true|false)/)?.[0] || content.slice(0, 180);
  return { id: item.id, version: String(item.version), quote };
}

function referenceKey(reference: Reference) {
  return JSON.stringify([reference.id, reference.version, reference.quote]);
}

const statusLabel = { passed: '业务断言通过', failed: '业务断言未通过', unavailable: '探针不可用' };
const diagnosisLabel = { confirmed: '支持诊断', rejected: '反驳诊断', inconclusive: '尚无法确认' };
const recoveryLabel = { verified: '已核对恢复', failed: '尚未恢复', not_attempted: '未尝试恢复' };

export default function OutcomePanel({ run, references, canVerify, demo = false, onMemory, onVerificationChange }: {
  run: Run;
  references: Reference[];
  canVerify: boolean;
  demo?: boolean;
  onMemory?: () => void;
  onVerificationChange?: (state: VerificationState) => void;
}) {
  const [saved, setSaved] = useState<Outcome | null>(null);
  const [diagnosis, setDiagnosis] = useState<OutcomeInput['diagnosis_assessment'] | ''>('');
  const [recovery, setRecovery] = useState<OutcomeInput['recovery_assessment'] | ''>('');
  const [diagnosisReason, setDiagnosisReason] = useState('');
  const [recoveryReason, setRecoveryReason] = useState('');
  const [selected, setSelected] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState<PendingAction>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [aggregate, setAggregate] = useState<OutcomeAggregate | null>(null);
  const [checks, setChecks] = useState<EvidenceSnapshot[]>([]);
  const [fresh, setFresh] = useState(false);
  const epoch = useRef(0);
  const formPanel = useRef<HTMLDetailsElement>(null);
  const savedNotice = useRef<HTMLParagraphElement>(null);
  const busy = pending !== null || loading;
  const latest = checks[0];
  const probe = useMemo(() => readProbe(latest), [latest]);
  const state = verificationState(latest, probe);
  const distance = probe?.response?.distance;
  const newerCheck = latest && saved && !saved.verification_references.some(
    (reference) => reference.id === latest.id && reference.version === String(latest.version),
  );
  const available = Array.from(new Map(
    [...checks.map(probeReference), ...references, ...(saved?.verification_references || [])]
      .map((reference) => [referenceKey(reference), reference]),
  ).values());

  const baseline = demo && references.find(({ quote }) => /"distance"\s*:\s*1\b/.test(quote));
  const config = demo && references.find(({ quote }) => /"self_distance"\s*:\s*1\b/.test(quote));
  const canSuggest = demo && !saved && run.request.service_id === 'route-demo'
    && run.action_receipt?.status === 'SUCCEEDED' && state === 'passed' && distance === 0;

  useEffect(() => {
    const token = ++epoch.current;
    setLoading(true);
    setError('');
    setNotice('');
    setAggregate(null);
    setFresh(false);
    setPending(null);
    setChecks([]);
    const history = run.request.mode === 'live' ? api.businessVerifications(run.id) : Promise.resolve({ items: [] });
    void Promise.allSettled([api.outcome(run.id), history]).then(([assessment, probes]) => {
      if (epoch.current !== token) return;
      const outcome = assessment.status === 'fulfilled' ? assessment.value.outcome : null;
      setSaved(outcome);
      setDiagnosis(outcome?.diagnosis_assessment || '');
      setRecovery(outcome?.recovery_assessment || '');
      setDiagnosisReason(outcome?.diagnosis_reason || '');
      setRecoveryReason(outcome?.recovery_reason || '');
      setSelected(outcome?.verification_references.map(referenceKey) || []);
      if (probes.status === 'fulfilled') setChecks(probes.value.items);
      if (assessment.status === 'rejected' || probes.status === 'rejected') {
        setError('部分核对记录读取失败，请刷新任务后核实。');
      }
      setLoading(false);
    });
    return () => { epoch.current++; };
  }, [run.id, run.request.mode]);

  useEffect(() => {
    if (!loading) onVerificationChange?.(state);
  }, [loading, state, onVerificationChange]);

  useEffect(() => {
    if (!notice || !savedNotice.current) return;
    // Closing a long assessment can otherwise leave the viewport on the older diagnosis.
    savedNotice.current.focus({ preventScroll: true });
    savedNotice.current.closest('section')?.scrollIntoView({ block: 'center' });
  }, [notice]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || !diagnosis || !recovery) return;
    const token = epoch.current;
    setError('');
    setNotice('');
    const verification = available.filter((reference) => selected.includes(referenceKey(reference)));
    if ((diagnosis !== 'inconclusive' || recovery !== 'not_attempted') && !verification.length) {
      setError('请勾选支持核对结论的证据。证据不足时可选“尚无法确认”和“未尝试恢复”。');
      return;
    }
    setPending('save');
    try {
      const { outcome } = await api.saveOutcome(run.id, {
        diagnosis_assessment: diagnosis, diagnosis_reason: diagnosisReason,
        recovery_assessment: recovery, recovery_reason: recoveryReason,
        verification_references: verification, expected_revision: saved?.revision || 0,
      });
      if (epoch.current !== token) return;
      setSaved(outcome);
      setNotice(`已保存人工核对 v${outcome.revision}`);
      setAggregate(null);
      if (formPanel.current) formPanel.current.open = false;
    } catch (failure) {
      if (epoch.current === token) setError(failure instanceof Error ? failure.message : '反馈保存失败');
    } finally {
      if (epoch.current === token) setPending(null);
    }
  }

  async function verify() {
    if (busy) return;
    const token = epoch.current;
    setPending('verify');
    setError('');
    setNotice('');
    try {
      const batch = await api.verifyBusiness(run.id);
      if (epoch.current !== token) return;
      if (!batch.items.length) {
        setError('本次未取得业务检查快照，请重新检查。');
        return;
      }
      setFresh(true);
      setChecks((previous) => [...batch.items, ...previous].slice(0, 20));
    } catch (failure) {
      if (epoch.current === token) setError(failure instanceof Error ? failure.message : '业务核对失败');
    } finally {
      if (epoch.current === token) setPending(null);
    }
  }

  function suggestAssessment() {
    if (!canSuggest || !latest || busy) return;
    const supportsDiagnosis = !!(run.diagnosis && baseline && config);
    setDiagnosis(supportsDiagnosis ? 'confirmed' : 'inconclusive');
    setDiagnosisReason(supportsDiagnosis
      ? '变更前同节点距离为 1，与配置 self_distance 的异常值一致。'
      : '复验已通过，现有引文不足以单独确认故障原因。');
    setRecovery('verified');
    setRecoveryReason(`复验返回同节点距离 ${distance}，满足登记的业务断言。`);
    const evidence = [probeReference(latest)];
    if (baseline) evidence.push(baseline);
    if (config) evidence.push(config);
    setSelected(evidence.map(referenceKey));
    setError('');
    setNotice('');
    if (formPanel.current) {
      formPanel.current.open = true;
      formPanel.current.querySelector('select')?.focus();
    }
  }

  async function summary() {
    if (busy) return;
    const token = epoch.current;
    setPending('aggregate');
    setError('');
    try {
      const result = await api.outcomeAggregate();
      if (epoch.current === token) setAggregate(result);
    } catch (failure) {
      if (epoch.current === token) setError(failure instanceof Error ? failure.message : '汇总读取失败');
    } finally {
      if (epoch.current === token) setPending(null);
    }
  }

  return <section className={s.panel} aria-label="人工核对与业务结果">
    <header className={s.heading}>
      <h3>人工核对与业务结果</h3>
      {state && <span className={s.badge} data-state={state}>{statusLabel[state]}</span>}
    </header>
    <div className={s.content}>
      {canVerify && <div className={s.probeAction}>
        <div>
          <h4>{latest ? '重新验证业务' : '验证业务恢复'}</h4>
          <p>{demo ? '用已登记的同节点查询检查距离是否为 0。' : '执行项目登记的只读请求，检查响应并保留证据。'}</p>
        </div>
        <button className={latest ? s.secondary : s.primary} type="button" disabled={busy} onClick={() => { void verify(); }}>
          <Icon name={latest ? 'refresh' : 'evidence'} size={17} />
          {pending === 'verify' ? '正在检查…' : latest ? '再次检查' : '运行只读业务检查并保存证据'}
        </button>
      </div>}
      {state && latest && <div key={latest.id} className={s.probeResult} data-state={state} data-fresh={fresh} role="status">
        <div className={s.receiptHeading}>
          <Icon name={state === 'passed' ? 'check' : 'info'} size={20} />
          <strong>{state === 'passed' ? '登记的业务断言通过。' : state === 'failed' ? '业务响应未满足登记断言。' : '当前无法验证业务响应。'}</strong>
        </div>
        <div className={s.metrics}>
          {baseline && <div><span>变更前距离</span><strong>1</strong></div>}
          {typeof distance === 'number' && <div><span>复验距离</span><strong>{distance}</strong></div>}
          {typeof probe?.http_status === 'number' && <div><span>HTTP 状态</span><strong>{probe.http_status}</strong></div>}
          {typeof probe?.elapsed_ms === 'number' && <div><span>请求耗时</span><strong>{probe.elapsed_ms.toFixed(1)} <small>ms</small></strong></div>}
        </div>
        <p>
          {probe?.request?.method && probe.request.path && <code>{probe.request.method} {probe.request.path} · </code>}
          {latest.observed_at ? new Date(latest.observed_at).toLocaleString('zh-CN', { hour12: false }) : '最近一次检查'} · 已保存证据
        </p>
      </div>}
      {canSuggest && <button type="button" className={s.primary} disabled={busy} onClick={suggestAssessment}>
        根据检查结果填写核对 <Icon name="arrow" size={16} />
      </button>}
      {checks.length > 0 && <details className={s.disclosure}>
        <summary>已保存的业务检查（{checks.length}）</summary>
        {checks.map((item) => <pre className={s.code} key={item.id}>{probeText(item)}</pre>)}
      </details>}
      {saved && <p className={s.saved}>
        上次人工核对 · {diagnosisLabel[saved.diagnosis_assessment]} · {recoveryLabel[saved.recovery_assessment]}
        {newerCheck && <small>这条记录未引用最近一次业务检查，可展开修订。</small>}
      </p>}
      <details ref={formPanel} className={s.disclosure}>
        <summary>{saved ? `已记录人工核对 v${saved.revision} · 查看或修订` : '尚未记录 · 填写本次核对'}</summary>
        <form className={s.form} onSubmit={(event) => { void submit(event); }}>
          <p>请核对诊断和恢复依据。保存后将记录为本机操作者的判断。</p>
          <div className={s.fields}>
            <div>
              <label>诊断核对<select aria-label="诊断核对" required value={diagnosis} disabled={busy} onChange={(event) => setDiagnosis(event.target.value as typeof diagnosis)}>
                <option value="">请明确选择</option>
                <option value="confirmed" disabled={!run.diagnosis}>有证据支持诊断</option>
                <option value="rejected" disabled={!run.diagnosis}>有证据反驳诊断</option>
                <option value="inconclusive">尚无法确认</option>
              </select></label>
              <label>诊断核对依据<textarea aria-label="诊断核对依据" required minLength={3} maxLength={2000} disabled={busy} value={diagnosisReason} onChange={(event) => setDiagnosisReason(event.target.value)} /></label>
            </div>
            <div>
              <label>业务恢复<select aria-label="业务恢复" required value={recovery} disabled={busy} onChange={(event) => setRecovery(event.target.value as typeof recovery)}>
                <option value="">请明确选择</option>
                <option value="verified">已通过运行证据核对恢复</option>
                <option value="failed">已尝试但尚未恢复</option>
                <option value="not_attempted">未尝试恢复</option>
              </select></label>
              <label>业务核对依据<textarea aria-label="业务核对依据" required minLength={3} maxLength={2000} disabled={busy} value={recoveryReason} onChange={(event) => setRecoveryReason(event.target.value)} /></label>
            </div>
          </div>
          <fieldset className={s.references}>
            <legend>核对引用 · 恢复结论至少选择一项运行证据</legend>
            {available.length ? available.map((reference) => {
              const id = referenceKey(reference);
              const checked = selected.includes(id);
              return <label className={s.checkbox} key={id}>
                <input type="checkbox" checked={checked} disabled={busy || (!checked && selected.length >= 20)}
                  onChange={() => setSelected((previous) => checked ? previous.filter((value) => value !== id) : [...previous, id])} />
                <span>{reference.quote}<small title={reference.version}>{reference.id} · v{reference.version.length > 24 ? reference.version.slice(0, 16) + '…' : reference.version}</small></span>
              </label>;
            }) : <p>先运行只读检查，或记录“尚无法确认”和“未尝试恢复”。</p>}
          </fieldset>
          <button className={s.primary} type="submit" disabled={busy}>{pending === 'save' ? '正在保存…' : '保存人工核对'}</button>
        </form>
      </details>
      {error && <p className={s.error} role="alert">{error}</p>}
      {notice && <p ref={savedNotice} tabIndex={-1} className={s.notice} role="status">{notice}</p>}
      {onMemory && run.status === 'SUCCEEDED' && !newerCheck && state === 'passed' &&
        saved?.diagnosis_assessment === 'confirmed' && saved.recovery_assessment === 'verified' &&
        <button type="button" className={s.primary} disabled={busy} onClick={onMemory}>
          前往记忆中心审核经验 <Icon name="arrow" size={16} />
        </button>}
      {!demo && <button className={s.link} type="button" disabled={busy} onClick={() => { void summary(); }}>查看真实项目的本机汇总</button>}
      {aggregate && <details open className={s.disclosure}>
        <summary>本机人工核对汇总</summary>
        <p>已核对 {aggregate.annotated_runs} / {aggregate.terminal_runs} 个结束任务。</p>
        <p>诊断 · 支持 {aggregate.diagnosis_assessments.confirmed} · 反驳 {aggregate.diagnosis_assessments.rejected} · 待确认 {aggregate.diagnosis_assessments.inconclusive}</p>
        <p>业务 · {aggregate.recovery_assessments.verified} / {aggregate.attempted_recovery_annotations} 次尝试记录为已恢复 · {aggregate.recovery_assessments.not_attempted} 次未尝试。</p>
        <a className={s.link} download="incidentdesk-outcome-aggregate.json" href={`data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(aggregate, null, 2))}`}>下载仅含统计的记录</a>
      </details>}
    </div>
  </section>;
}
