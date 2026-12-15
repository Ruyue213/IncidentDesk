import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import type { ActionReceipt, Reference, Run } from './types.ts';
import Icon from './Icon.tsx';
import s from './Recovery.module.css';

const receiptLabel = {
  STARTED: '已开始执行',
  SUCCEEDED: '操作已完成',
  FAILED: '执行失败',
  UNKNOWN: '结果待核实',
};

function Diff({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  const lines = text.split('\n');
  if (lines.at(-1) === '') lines.pop();
  const rows = lines.map((line, index) => {
    const header = (index === 0 && line.startsWith('--- ')) || (index === 1 && line.startsWith('+++ ')) || line.startsWith('@@');
    const kind = header ? 'header' : line.startsWith('-') ? 'remove' : line.startsWith('+') ? 'add' : 'context';
    return { line, index, kind };
  });
  const changed = rows.filter(({ kind }) => kind === 'remove' || kind === 'add');
  const compact = changed.length > 0 && changed.length !== rows.length;
  const visible = compact && !expanded ? changed : rows;
  return <div className={s.change}>
    <div className={s.changeHeading}>
      <strong>配置变更预览</strong>
      <span className={s.removal}>− 原值</span><span className={s.addition}>+ 新值</span>
      {compact && <button type="button" className={s.link} aria-expanded={expanded} aria-controls="frozen-diff" onClick={() => setExpanded(!expanded)}>
        {expanded ? '仅看变更' : '完整差异'}
      </button>}
    </div>
    <pre id="frozen-diff" aria-label="配置变更差异" className={s.diff}>
      {visible.length ? visible.map(({ line, kind, index }) => (
        <span key={index} data-kind={kind}>{line || '\u00a0'}</span>
      )) : '无文本差异'}
    </pre>
  </div>;
}

function Receipt({ receipt }: { receipt: ActionReceipt }) {
  const result = receipt.result;
  const success = receipt.status === 'SUCCEEDED';
  return <div className={s.receipt} data-state={receipt.status}>
    <div className={s.receiptHeading}>
      <Icon name={success ? 'check' : receipt.status === 'STARTED' ? 'clock' : 'info'} size={20} />
      <strong>{success && result?.path ? '已写入 ' + result.path : receiptLabel[receipt.status]}</strong>
    </div>
    {result?.message && <p>{result.message}</p>}
    {result?.error_type && <p>错误类型 · {result.error_type}</p>}
    {receipt.status === 'UNKNOWN' && <p>请先核对服务进程与文件状态。结果未知的操作不会自动重放。</p>}
    {result?.health_after && <p>
      执行后健康检查 · {result.health_after.http_status ? `HTTP ${result.health_after.http_status}` : result.health_after.status}
    </p>}
    {success && <p>业务恢复以实际请求的复验结果为准。</p>}
    <details className={s.disclosure}>
      <summary>查看执行回执</summary>
      <dl className={s.facts}>
        <dt>操作编号</dt><dd>{receipt.operation_id}</dd>
        {result?.pid !== undefined && <><dt>进程 PID</dt><dd>{result.pid}</dd></>}
        {result?.recovery_verified === true && <><dt>进程与健康端点</dt><dd>已通过核查</dd></>}
        {result?.listener_verified !== undefined && <><dt>监听端口归属</dt><dd>{result.listener_verified ? '已核实' : '未核实'}</dd></>}
        {result?.path && <><dt>配置文件</dt><dd>{result.path}</dd></>}
        {result?.backup_id && <><dt>备份编号</dt><dd>{result.backup_id}</dd></>}
        {result?.before_sha256 && <><dt>修改前 SHA-256</dt><dd>{result.before_sha256}</dd></>}
        {result?.after_sha256 && <><dt>修改后 SHA-256</dt><dd>{result.after_sha256}</dd></>}
        {result?.health_before && <><dt>执行前健康检查</dt><dd>{result.health_before.status}{result.health_before.http_status ? ` · HTTP ${result.health_before.http_status}` : ''}</dd></>}
        {result?.health_after && <><dt>执行后健康检查</dt><dd>{result.health_after.status}{result.health_after.http_status ? ` · HTTP ${result.health_after.http_status}` : ''}</dd></>}
      </dl>
    </details>
  </div>;
}

export default function ServiceActionPanel({ run, pending, busy, referenceButton, onDecision }: {
  run: Run;
  pending: boolean;
  busy: string | null;
  referenceButton: (reference: Reference, index: number) => ReactNode;
  onDecision: (decision: 'approve' | 'reject') => void;
}) {
  const operation = run.operation;
  const receipt = run.action_receipt;
  const receiptBox = useRef<HTMLDivElement>(null);
  const previous = useRef({ id: run.id, status: receipt?.status });
  useEffect(() => {
    const changed = previous.current.id === run.id && previous.current.status !== receipt?.status;
    previous.current = { id: run.id, status: receipt?.status };
    if (changed && receipt && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      receiptBox.current?.animate([{ opacity: 0, transform: 'translateY(5px)' }, { opacity: 1, transform: 'none' }], { duration: 200, easing: 'ease-out' });
    }
  }, [run.id, receipt?.status]);

  if (!operation || operation.kind !== 'service_action') return null;
  const { request, preview } = operation.params;
  const label = receipt ? receiptLabel[receipt.status] : operation.decision === 'reject'
    ? '已拒绝执行' : operation.decision === 'approve' ? '已批准 · 等待回执' : pending ? '等待人工批准' : '审批已关闭';
  const target = preview?.target || run.request.service_id;
  const title = preview?.title || (request?.action === 'restart_service' ? '重启本机服务' : '更新服务配置');

  const proposal = <>
    <div className={s.target}>
      <Icon name="file" size={17} />
      <strong>{target}{request?.path && target !== request.path && <span> / {request.path}</span>}</strong>
      <span>冻结版本 v{operation.draft_version}</span>
    </div>
    {request?.reason && <p className={s.reason}>{request.reason}</p>}
    {preview?.command && <div className={s.change}>
      <div className={s.changeHeading}><strong>将执行的程序与参数</strong></div>
      <pre className={s.code} aria-label="启动命令预览">{JSON.stringify(preview.command, null, 2)}</pre>
    </div>}
    {preview?.diff !== undefined && <Diff key={operation.id} text={preview.diff} />}
    {!!request?.references?.length && <div className={s.sources}>
      <strong>审批依据</strong>
      {request.references.map(referenceButton)}
    </div>}
    {!!preview?.warnings?.length && <ul className={s.warnings}>
      {preview.warnings.map((warning) => <li key={warning}>{warning}</li>)}
    </ul>}
    <details className={s.disclosure}>
      <summary>核对冻结操作与文件摘要</summary>
      <dl className={s.facts}>
        <dt>操作编号</dt><dd>{operation.id}</dd>
        <dt>操作摘要</dt><dd>{operation.params_digest}</dd>
        {preview?.before_sha256 && <><dt>文件 SHA-256</dt><dd>{preview.before_sha256}</dd></>}
      </dl>
    </details>
  </>;

  return <section className={s.panel} data-pending={pending} aria-labelledby="action-title">
    <header className={s.heading}>
      <h3 id="action-title">{title}</h3>
      <span className={s.badge} data-state={receipt?.status || (pending ? 'pending' : 'closed')}>{label}</span>
    </header>
    <div className={s.content}>
      {receipt && <div ref={receiptBox}><Receipt receipt={receipt} /></div>}
      {receipt || operation.decision ? <details className={s.disclosure}>
        <summary>查看已冻结的操作预览</summary>{proposal}
      </details> : proposal}
    </div>
    {pending && !receipt && <footer className={s.decisions}>
      <p>本次批准仅适用于上方冻结操作。</p>
      <div>
        <button type="button" className={s.secondary} aria-label="拒绝当前服务操作" disabled={!!busy} onClick={() => onDecision('reject')}>
          {busy === 'reject' ? '记录中…' : '拒绝执行'}
        </button>
        <button type="button" className={s.primary} aria-label="批准当前服务操作" disabled={!!busy || !preview || !request} onClick={() => onDecision('approve')}>
          <Icon name="check" size={17} />{busy === 'approve' ? '记录中…' : '批准并执行此操作'}
        </button>
      </div>
    </footer>}
    {!receipt && !pending && <p className={s.footnote}>
      {operation.decision === 'reject' ? '操作已拒绝，本次变更已取消。' : operation.decision === 'approve' ? '已记录批准，正在等待实际执行回执。' : '本次审批已关闭。'}
    </p>}
  </section>;
}
