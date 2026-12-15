import type { CSSProperties } from 'react';

const paths = {
  book: 'M12 6C9 4 6 4 2 5v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1Zm0 0v14',
  pulse: 'M2 13h5l3-9 4 16 3-10 2 3h3',
  play: 'M7 4.8a1 1 0 0 1 1.5-.85l12 7.2a1 1 0 0 1 0 1.7l-12 7.2a1 1 0 0 1-1.5-.85Z',
  screen: 'M3 4h18v13H3zM8 21h8M12 17v4',
  shrink: 'M3 8h5V3M21 8h-5V3M3 16h5v5M21 16h-5v5',
  route: 'M6 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm12 14a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM9 5h7a3.5 3.5 0 0 1 0 7H8a3.5 3.5 0 0 0 0 7h7',
  shield: 'M12 2 3.5 5.5V11c0 5.5 4 8.8 8.5 11 4.5-2.2 8.5-5.5 8.5-11V5.5L12 2ZM8.5 12l2.5 2.5L16 9.5',
  layers: 'm12 3 10 5-10 5L2 8l10-5Zm-10 9 10 5 10-5M2 16l10 5 10-5',
  search: 'M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0Zm-2 4.5 6 6',
  sliders: 'M3 7h5m4 0h9M3 17h9m4 0h5M8 4h4v6H8zm4 10h4v6h-4z',
  warning: 'M10.3 4.5a2 2 0 0 1 3.4 0L22 19a1.4 1.4 0 0 1-1.2 2H3.2a1.4 1.4 0 0 1-1.2-2zM12 10v4m0 3v.1',
  history: 'M3 11a9 9 0 1 1 2.1 6.9M3 5v6h6m3-4v5l3 2',
  server: 'M3 4h18v6H3zM3 14h18v6H3zM7 7h.1M7 17h.1',
  plus: 'M12 5v14M5 12h14',
  refresh: 'M20 7v5h-5M4 17v-5h5M6.1 7a7 7 0 0 1 11.6-1L20 9M4 15l2.3 3A7 7 0 0 0 18 17',
  arrow: 'M5 12h14M13 6l6 6-6 6',
  close: 'M6 6l12 12M18 6 6 18',
  file: 'M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9zM14 3v6h6M8 13h8M8 17h5',
  check: 'M5 12l4 4L19 6',
  clock: 'M12 8v4l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0',
  evidence: 'M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M21 16v3a2 2 0 0 1-2 2h-3M8 21H5a2 2 0 0 1-2-2v-3M7 12h10M12 7v10',
  chevron: 'M9 5l7 7-7 7',
  info: 'M12 11v6M12 7h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0',
} as const;

export default function Icon({ name, size = 18, style }: {
  name: keyof typeof paths; size?: number; style?: CSSProperties;
}) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={style}><path d={paths[name]} /></svg>;
}
