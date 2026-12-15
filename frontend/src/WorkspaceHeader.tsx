import Icon from './Icon.tsx';
import { DemoReset } from './InterviewDemo.tsx';
import type { DemoSession } from './types.ts';
import s from './App.module.css';

interface Props {
  presentation: boolean;
  onTogglePresentation: () => void;
  demo: DemoSession | null;
  runId: string | null;
  apiOnline: boolean | null;
  openSettings: (tab: 'model' | 'projects') => void;
  busy: boolean;
}

export default function WorkspaceHeader({ presentation, onTogglePresentation, demo, runId, apiOnline, openSettings, busy }: Props) {
  return <header className={s.topbar}>
    <a className={s.brand} href="/" aria-label="IncidentDesk 工作台">
      <span className={s.brandMark}><Icon name="pulse" size={26}/></span>
      <span>Incident<span className={s.brandLight}>Desk</span></span>
      <span className={s.brandDivider}/>
      <span className={s.productName}>诊断工作台</span>
    </a>
    <div className={s.headerMeta}>
      <span className={s.apiStatus} data-online={apiOnline}>
        <span/>{apiOnline === null ? '连接中' : !apiOnline ? 'API 连接中断' : demo ? '本地演示 · 离线脚本' : '本机 API 已连接'}
      </span>
      {!presentation && !demo && <>
        <button type="button" className={s.headerButton} onClick={() => openSettings('projects')}>
          <Icon name="sliders" size={16}/>项目设置
        </button>
        <button type="button" className={s.headerButton} onClick={() => openSettings('model')}>
          <Icon name="layers" size={16}/>模型设置
        </button>
      </>}
      <button type="button" className={s.headerButton} aria-pressed={presentation} onClick={onTogglePresentation}>
        <Icon name={presentation ? 'shrink' : 'screen'} size={17}/>
        {presentation ? '退出演示视图' : '演示视图'}
      </button>
      {demo && <DemoReset demo={demo} runId={runId} disabled={busy}/>}
    </div>
  </header>;
}
