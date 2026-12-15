import { useEffect, useRef, useState } from 'react';
import { ApiError, request } from './api.ts';
import Icon from './Icon.tsx';
import { isTerminal } from './state.ts';
import type { Run } from './types.ts';
import s from './MemoryCenter.module.css';

const fieldLabels = {
  symptoms: '故障现象', cause: '确认根因', scope: '适用条件', signals: '支持信号',
  counter_evidence: '反证或边界', resolution: '处置方法', verification: '复验方法',
};
const required = ['symptoms', 'cause', 'scope'];
const fieldKeys = Object.keys(fieldLabels) as (keyof typeof fieldLabels)[];
const states = { active: '可召回', conflict: '冲突暂停', merged: '已合并', superseded: '已被取代' };
const modes = { off: '本次未启用', standard: '标准排序', experimental: '实验性排序' };
const feedbacks = { helpful: '有帮助', irrelevant: '无关', misleading: '存在误导', outdated: '已失效' };
const relations = {
  duplicate: ['合并重复', '保留 A 供召回，B 保留来源记录。'],
  complement: ['互补', '两条经验分别保留，可共同核对。'],
  conflict: ['冲突', '暂停双方召回，直到重新核实。相似现象下的不同根因可以并存。'],
  supersede: ['取代', 'A 取代 B，后续任务不再召回 B。'],
  clear: ['清除关系', '解除这两条经验的关系，按剩余规则重新判断可用性。'],
};
type Fields = Record<keyof typeof fieldLabels, string>;
type Draft = { note: string; fields: Fields; revision: number };
type Item = {
  run_id: string; note: string; fields: Fields | null; revision: number; token: string;
  expires_at: string; state: keyof typeof states; helpful: number; harmful: number;
};
type Pair = { source: string; target: string };
type Relation = Pair & { kind: Exclude<keyof typeof relations, 'clear'>; reason: string; decision_token?: string };
type Audit = {
  source: string; token: string; rank: number; score: number; lexical: number; dense: number | null;
  adjustment: number; feedback: keyof typeof feedbacks | null; available: boolean;
};
type Pattern = { cause: string; scope: string; sources: string[]; skill?: string };
type Center = {
  items: Item[]; draft: Draft | null; relations: Relation[]; suggestions: Relation[];
  audit: Audit[]; mode: keyof typeof modes;
  receipt?: { engine: string; candidates: number } | null;
  layers: { working: number; episodes: number; patterns: Pattern[]; skills: string[]; procedures?: {id: string; title: string; goal: string; workflow: string[]; version: string}[] };
};
type Save = (path: string, body: object | null, success: string) => void;
type Actions = { busy: boolean; save: Save; onSource: (id: string) => void };
const url = (id: string) => '/api/runs/' + encodeURIComponent(id) + '/memories';
const short = (id: string) => '#' + id.slice(0, 8);
const problem = (error: unknown) => error instanceof ApiError && error.status === 409
  ? '项目、复验、笔记或关联已发生变化，请刷新后重新核对。'
  : error instanceof Error ? error.message : '请求未完成，请刷新核对。';
const date = (value: string) => new Date(value).toLocaleDateString('zh-CN', { timeZone: 'Asia/Shanghai' });

function Source({ id, onSource }: Pick<Actions, 'onSource'> & { id: string }) {
  return <button className={s.link} type="button" title={'打开来源任务 ' + id} onClick={() => onSource(id)}>
    {short(id)} <Icon name="arrow" size={13} />
  </button>;
}

function DraftEditor({ draft, existing, busy, save }: Pick<Actions, 'busy' | 'save'> & {
  draft: Draft; existing?: Item;
}) {
  const [fields, setFields] = useState(existing?.fields ?? draft.fields);
  const [note, setNote] = useState(existing?.note ?? draft.note);
  const [days, setDays] = useState('30');
  return <details className={s.editor} open={!existing}>
    <summary>{existing ? '修订本次经验' : '本次经验草稿'} · 人工核对 v{draft.revision}</summary>
    <form onSubmit={event => {
      event.preventDefault();
      save('', { fields, note: note.trim(), days: Number(days), revision: draft.revision,
        expected_token: existing?.token ?? null }, '已保存到本项目的审核经验。');
    }}>
      <p className={s.meta}>{existing ? '替换后重置有效期，请重新核对关联和反馈。' :
        '本机已按规则提取草稿。请逐项核对原始证据并删除敏感内容，提交后才会入库。'}</p>
      <div className={s.fields}>{fieldKeys.map(key =>
        <label key={key}>{fieldLabels[key]}{required.includes(key) && <small>必填</small>}
          <textarea rows={2} aria-label={fieldLabels[key]} value={fields[key]} required={required.includes(key)}
            maxLength={300} disabled={busy} onChange={e => setFields({ ...fields, [key]: e.target.value })}/>
        </label>)}</div>
      <label>审核笔记 <small>{note.length} / 400</small>
        <textarea aria-label="审核笔记" rows={3} value={note} required minLength={5} maxLength={400}
          disabled={busy} onChange={e => setNote(e.target.value)}/>
      </label>
      <p className={s.meta}>仅上方笔记可在未来任务明确勾选后发给模型。编辑其他字段时，请同步核对笔记。</p>
      <div className={s.row}>
        <label>有效期 <select aria-label="有效期" value={days} disabled={busy} onChange={e => setDays(e.target.value)}>
          {[7, 30, 90].map(n => <option key={n} value={n}>{n} 天</option>)}
        </select></label>
        <button type="submit" className={s.primary} disabled={busy || note.trim().length < 5 ||
          fieldKeys.some(key => required.includes(key) && !fields[key].trim())}>
          <Icon name="check" size={16}/>{existing ? '审核并替换本次经验' : '审核并保存经验'}
        </button>
      </div>
    </form>
  </details>;
}

function CaseDetail({ item }: { item: Item }) {
  const fields = item.fields;
  return <>
    <p className={s.note}>{item.note}</p>
    {fields && <details className={s.facts}>
      <summary>查看结构化经验</summary>
      <dl>{fieldKeys.map(key => fields[key] && <div key={key}>
        <dt>{fieldLabels[key]}</dt><dd>{fields[key]}</dd>
      </div>)}</dl>
    </details>}
  </>;
}

function Library({ items, busy, save, onSource }: Actions & { items: Item[] }) {
  const [filter, setFilter] = useState('');
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(10);
  const [removing, setRemoving] = useState('');
  const needle = query.trim().toLowerCase();
  const matches = items.filter(item => (!filter || item.state === filter) && (!needle ||
    [item.run_id, item.note, ...Object.values(item.fields ?? {})].some(value => value.toLowerCase().includes(needle))));
  return <section>
    <div className={s.row}><h4>已审核经验</h4><span className={s.meta}>匹配 {matches.length} / {items.length}</span></div>
    {items.length > 0 && <div className={s.filters}>
      <input aria-label="搜索已审核经验" type="search" placeholder="搜索笔记、根因或任务 ID" value={query}
        onChange={e => { setQuery(e.target.value); setLimit(10); }} />
      <select aria-label="经验状态" value={filter} onChange={e => { setFilter(e.target.value); setLimit(10); }}>
        <option value="">全部状态</option>
        {Object.entries(states).map(([key, text]) => <option value={key} key={key}>{text}</option>)}
      </select>
    </div>}
    {!matches.length && <p className={s.quiet}>{items.length ? '没有匹配项，请调整筛选条件。' : '这个项目版本还没有有效期内的审核经验。'}</p>}
    {matches.slice(0, limit).map(item => <article key={item.run_id} className={s.item}>
      <div className={s.line}>
        <span className={s.badge} data-state={item.state}>{states[item.state]}</span>
        <Source id={item.run_id} onSource={onSource}/>
        <span className={s.meta}>复核 v{item.revision} · {date(item.expires_at)} 到期</span>
      </div>
      <CaseDetail item={item}/>
      <div className={s.row}>
        <span className={s.meta}>有帮助 {item.helpful} · 负面反馈 {item.harmful}</span>
        {removing === item.token ? <div className={s.line}>
          <button className={s.danger} type="button" disabled={busy} onClick={() => {
            save(url(item.run_id) + '?token=' + encodeURIComponent(item.token), null, '已撤销。后续任务不会再召回这条笔记。');
            setRemoving('');
          }}>确认撤销</button>
          <button className={s.button} type="button" onClick={() => setRemoving('')}>取消</button>
        </div> : <button className={s.link} type="button" disabled={busy} onClick={() => setRemoving(item.token)}>撤销</button>}
      </div>
    </article>)}
    {matches.length > limit && <button className={s.button} type="button" onClick={() => setLimit(n => n + 10)}>再显示 10 条</button>}
  </section>;
}

function Recall({ data, terminal, busy, save, onSource }: Actions & { data: Center; terminal: boolean }) {
  return <section>
    <div className={s.row}><h4>本次召回审计</h4><span className={s.badge}>{modes[data.mode]}</span></div>
    <p className={s.meta}>本次有 {data.layers.working} 条证据快照。历史提示只提供排查方向，仍须依据本次证据判断。</p>
    {data.receipt && <p className={s.meta}>{data.receipt.engine} · {data.receipt.candidates} 条候选</p>}
    {!data.audit.length ? <p className={s.quiet}>{data.mode === 'off' ?
      '新任务勾选「参考已审核经验」后，才会查找同项目、同版本的笔记。' :
      data.receipt ? '未召回可用经验。' : '本次没有召回记录。'}</p> : <p className={s.meta}>{terminal ?
      '请按实际帮助程度反馈，可随时修正。标记失效后仍需在案例库撤销该经验。' :
      '任务结束后可以逐条反馈。'}</p>}
    {data.audit.map(entry => {
      const item = data.items.find(i => i.run_id === entry.source && i.token === entry.token);
      return <article key={entry.source} className={s.item}>
        <div className={s.line}>
          <span className={s.rank}>{entry.rank}</span>
          <Source onSource={onSource} id={entry.source}/>
          <strong>总分 {entry.score.toFixed(3)}</strong>
        </div>
        <div className={s.scores}>
          <span>词项 {entry.lexical.toFixed(3)}</span>
          <span>向量 {entry.dense?.toFixed(3) ?? '未使用'}</span>
          <span>调整 {entry.adjustment > 0 && '+'}{(entry.adjustment * 100).toFixed(1)}%</span>
        </div>
        {entry.available && item ? <p className={s.note}>{item.note}</p> :
          <p className={s.warning}>该版本已不可用，仅保留召回记录。</p>}
        {terminal && entry.available && item ? <div className={s.line} role="group" aria-label={'反馈 ' + short(entry.source)}>
          {Object.entries(feedbacks).map(([key, text]) => <button type="button" className={s.button}
            key={key} aria-pressed={key === entry.feedback} disabled={busy || key === entry.feedback}
            onClick={() => save('/feedback', { source: entry.source, token: entry.token, feedback: key },
              '已更新 ' + short(entry.source) + ' 的反馈。')}>{text}</button>)}
        </div> : entry.feedback && <span className={s.meta}>原反馈 · {feedbacks[entry.feedback]}</span>}
      </article>;
    })}
  </section>;
}

function Relationships({ data, save, onSource, busy }: Actions & { data: Center }) {
  const [choice, setChoice] = useState<Pair & { kind: keyof typeof relations | '' }>();
  const [limit, setLimit] = useState(8);
  const review = useRef<HTMLFormElement>(null);
  const { items, suggestions } = data;
  const cases = new Map(items.map(item => [item.run_id, item]));
  const a = choice && cases.get(choice.source);
  const b = choice && cases.get(choice.target);
  const previous = a && b && data.relations.find(link => (link.source === a.run_id && link.target === b.run_id)
    || (link.source === b.run_id && link.target === a.run_id));
  function selectPair(pair: Pair & { kind: keyof typeof relations | '' }) {
    setChoice(pair);
    requestAnimationFrame(() => review.current?.focus());
  }
  const row = (link: Relation) => <article key={link.source + ':' + link.target} className={s.item}>
    <div className={s.row}>
      <span className={s.badge} data-state={link.kind}>{relations[link.kind][0]}</span>
      <button className={s.link} type="button" disabled={busy} onClick={() => selectPair(link)}>
        核对关系 <Icon name="arrow" size={14}/>
      </button>
    </div>
    <p>{short(link.source)} → {short(link.target)}</p>
    <p className={s.meta}>{link.reason}</p>
  </article>;
  return <section>
    <div className={s.row}><h4>经验关系</h4>
      <button className={s.button} type="button" disabled={busy || items.length < 2}
        onClick={() => selectPair({ source: '', target: '', kind: '' })}>手动关联</button>
    </div>
    <p className={s.meta}>关联建议需人工核对才生效。合并与取代保留两份来源，可手动解除。发生冲突或取代后，若另一方撤销或到期，被暂停的案例须重新审核。</p>
    {choice && <form ref={review} tabIndex={-1} className={s.comparison} onSubmit={e => {
      e.preventDefault();
      if (!a || !b || a === b || !choice.kind || (choice.kind === 'clear' && !previous)) return;
      save('/relation', { source: a.run_id, target: b.run_id, source_token: a.token, target_token: b.token,
        kind: choice.kind, expected_relation: previous?.decision_token ?? null }, '已更新经验关系。');
    }}>
      {(['source', 'target'] as const).map((side, index) => {
        const current = index ? b : a;
        return <div key={side}>
          <label>经验 {index ? 'B' : 'A'}
            <select required value={choice[side]} disabled={busy} onChange={event =>
              setChoice({ ...choice, [side]: event.target.value, kind: '' })}>
              <option value="">选择一条经验</option>
              {items.map(item => <option key={item.run_id} value={item.run_id} disabled={item === (index ? a : b)}>
                {short(item.run_id)} · {item.fields?.cause || item.note.slice(0, 55)}
              </option>)}
            </select>
          </label>
          {current && <CaseDetail item={current}/>}
        </div>;
      })}
      <div className={s.row}>
        <label>关系类型 <select aria-label="关系类型" required value={choice.kind} disabled={busy || !a || !b}
          onChange={e => setChoice({ ...choice, kind: e.target.value as typeof choice.kind })}>
          <option value="">选择关系</option>
          {Object.entries(relations).map(([key, value]) => (key !== 'clear' || previous) &&
            <option value={key} key={key}>{value[0]}</option>)}
        </select></label>
        <button type="button" className={s.link} disabled={!a || !b || busy}
          onClick={() => setChoice({ source: choice.target, target: choice.source, kind: '' })}>交换 A 与 B</button>
      </div>
      {previous && <p className={s.meta}>当前关系 · {short(previous.source)} → {short(previous.target)} · {relations[previous.kind][0]}</p>}
      {choice.kind && <p className={s.warning}>{relations[choice.kind][1]}</p>}
      <div className={s.line}>
        <button className={s.primary} type="submit" disabled={busy || !choice.kind || !a || !b || a === b}>确认关系</button>
        <button type="button" className={s.button} disabled={busy} onClick={() => setChoice(undefined)}>取消</button>
      </div>
    </form>}
    <div className={s.group}><strong>待核对建议 · {suggestions.length}</strong>
      {suggestions.slice(0, limit).map(row)}
      {suggestions.length > limit && <button type="button" className={s.button} onClick={() => setLimit(n => n + 8)}>更多建议</button>}
    </div>
    <div className={s.group}><strong>已确认关系 · {data.relations.length}</strong>{data.relations.map(row)}</div>
    <div className={s.group}><strong>跨案例规律 · {data.layers.patterns.length}</strong>
      {!data.layers.patterns.length && <p className={s.meta}>暂无可归纳的共同规律。</p>}
      {data.layers.patterns.map(pattern => <article key={JSON.stringify([pattern.cause, pattern.scope])} className={s.item}>
        <strong>{pattern.cause}</strong><p>{pattern.scope}</p>{pattern.skill && <p className={s.meta}>可参考技能 · {pattern.skill}</p>}
        <div className={s.line}>{pattern.sources.map(id => <Source id={id} key={id} onSource={onSource}/>)}</div>
      </article>)}
    </div>
  </section>;
}

export default function MemoryCenter({ run, onSource, onReview }: {
  run: Run; onSource: (id: string) => void; onReview: () => void;
}) {
  const [data, setData] = useState<Center>();
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [layer, setLayer] = useState<'working' | 'episodes' | 'patterns' | 'skills'>('episodes');
  const write = useRef(false);
  const message = useRef<HTMLDivElement>(null);
  const endpoint = url(run.id);
  useEffect(() => {
    const controller = new AbortController();
    setBusy(true); setError('');
    void request<Center>(endpoint + '/center', { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setData(value);
    }).catch(reason => {
      if (!controller.signal.aborted) { setData(undefined); setError(problem(reason)); }
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [endpoint, run.status, refresh]);
  useEffect(() => {
    if ((error || notice) && !busy) message.current?.focus();
  }, [busy, error, notice]);

  async function save(path: string, body: object | null, success: string) {
    if (busy || write.current) return;
    setBusy(true); setNotice(''); setError(''); write.current = true;
    try {
      if (body) await request(endpoint + path, { method: 'POST', body: JSON.stringify(body) });
      else await request(path, { method: 'DELETE' });
      setNotice(success);
      setRefresh(n => n + 1);
    } catch (reason) {
      setError(problem(reason)); setBusy(false);
    } finally { write.current = false; }
  }

  const own = data?.items.find(item => item.run_id === run.id);
  const actions = { save, busy, onSource: (id: string) => id === run.id ? onReview() : onSource(id) };
  const sections = data && [
    { id: 'working', icon: 'evidence', label: '召回审计', count: data.audit.length, sub: '本次提示' },
    { id: 'episodes', icon: 'book', label: '案例库', count: data.layers.episodes, sub: '审核经验' },
    { id: 'patterns', icon: 'route', label: '关系与规律', count: data.suggestions.length, sub: '待核对' },
    { id: 'skills', icon: 'layers', label: '排查技能', count: data.layers.skills.length, sub: '可用技能' },
  ] as const;
  return <section className={s.center} aria-label="记忆中心" aria-busy={busy}>
    <div className={s.row}>
      <h3><Icon name="book" size={19}/> 记忆中心</h3>
      <span className={s.meta}>项目 v{run.request.project_version}</span>
      <button type="button" className={s.link} aria-label="刷新记忆中心" disabled={busy}
        onClick={() => { setNotice(''); setRefresh(n => n + 1); }}><Icon name="refresh" size={15}/> 刷新</button>
    </div>
    {busy && !data && <p className={s.meta} role="status">正在读取本项目的经验…</p>}
    <div className={s.messages} ref={message} tabIndex={-1}>
      {notice && <p className={s.success} role="status">{notice}</p>}
      {error && <p className={s.warning} role="alert">{error}</p>}
    </div>
    {data && sections && <>
      <div className={s.layers} role="group" aria-label="记忆层级">
        {sections.map(item => <button key={item.id} type="button" aria-pressed={layer === item.id}
          onClick={() => setLayer(item.id)}>
          <strong><Icon name={item.icon} size={15}/>{item.label}</strong>
          <span>{item.count} · {item.sub}</span>
        </button>)}
      </div>
      <div hidden={layer !== 'working'}>
        <Recall data={data} terminal={isTerminal(run.status)} {...actions}/>
      </div>
      <div hidden={layer !== 'episodes'}>
        {data.draft ? <DraftEditor key={data.draft.revision + ':' + (own?.token ?? '')}
          draft={data.draft} existing={own} save={save} busy={busy}/> :
          <div className={s.quiet}>请先在「诊断与处置」确认诊断和恢复，并引用最新通过的业务复验。
            <button className={s.link} type="button" onClick={onReview}>查看本次诊断 <Icon name="arrow" size={14}/></button>
          </div>}
        <Library items={data.items} {...actions}/>
      </div>
      <div hidden={layer !== 'patterns'}><Relationships key={refresh} data={data} {...actions}/></div>
      <div hidden={layer !== 'skills'}>
        <h4>排查技能</h4>
        <p className={s.meta}>新建任务时可选择排查技能。经验审核不会自动更改技能或授予执行权限。</p>
        {data.layers.procedures?.length ? data.layers.procedures.map(skill => <details key={skill.id} className={s.item}>
          <summary>{skill.title} · v{skill.version}</summary>
          <p>{skill.goal}</p>
          <p className={s.meta}>预设取证步骤 · {skill.workflow.join(' → ')}</p>
          <p className={s.meta}>关联规律 · {data.layers.patterns.filter(pattern => pattern.skill === skill.title).length}</p>
        </details>) : <ul className={s.skills}>{data.layers.skills.map(skill => <li key={skill}>
          <Icon name="route" size={16}/>{skill}
        </li>)}</ul>}
      </div>
    </>}
  </section>;
}
