'use client';

/**
 * /radar — Buy Radar. ONE page instead of Coiled Springs + Rebounds + Momentum.
 *
 * Those three menus answered the same question ("what should I buy?") with
 * three hand-written scores. A point-in-time audit found none of them beat
 * buying a random stock, so their ideas became INPUTS to one model:
 *
 *   1. the MARKET LIGHT   — is today a day to buy at all?
 *   2. the BUY LIST       — every buy-grade stock, best first (no cap)
 *   3. everything ranked  — with a Coil / Rebound / Momentum tag per stock
 *
 * Reads /api/radar (src/opportunity_engine.py). Numbers in the "honest
 * numbers" block come straight from the model's out-of-sample test.
 */

import { Suspense, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import axios from 'axios';
import { Crosshair, RefreshCw, Search, Mail, Check, X as XIcon } from 'lucide-react';
import FullAnalysisModal from '../components/FullAnalysisModal';
import { useAuth } from '../components/AuthProvider';

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

type Light = 'GREEN' | 'AMBER' | 'RED';
type Setup = 'COIL' | 'REBOUND' | 'MOMENTUM' | 'OTHER';
type Verdict = 'BUY' | 'CAREFUL' | 'WAIT' | 'SKIP_Z' | 'NEAR' | null;

interface Stat {
  n: number; win?: number; avg?: number; med?: number;
  avg_win?: number | null; avg_loss?: number | null; pf?: number | null;
}

interface Stock {
  rank: number;
  pos?: number;
  strongest?: boolean;
  ticker: string;
  sector: string | null;
  category: string | null;
  price: number;
  day_pct: number | null;
  score: number;
  win_pct: number | null;
  setup: Setup;
  verdict: Verdict;
  why: string[];
  caution: string | null;
  flags: string[];
  stop: number;
  hold_until: string;
  rvol: number | null;
  below_high_pct: number | null;
  ret60_pct: number | null;
  turnover20: number | null;
  spark: number[];
}

interface LightBlock {
  state: Light;
  title: string;
  note: string;
  checks: { label: string; ok: boolean; detail: string }[];
  history: { date: string; state: Light }[];
}

interface Portfolio { slots: number; cagr: number; max_dd: number; trades: number }

interface TrackRecord {
  period: string;
  buys: Stat; buys_first5: Stat; buys_amber: Stat; buys_red: Stat; failed_bar: Stat;
  buys_tight_stop: Stat; market: Stat;
  days_with_buys_pct: number;
  per_day: { median: number; p90: number; max: number };
  by_year: { year: string; buys: Stat; market: Stat }[];
  portfolio5: Portfolio; portfolio10: Portfolio; portfolio20: Portfolio;
}

interface RecentDay {
  day: string; light: Light | null; avg_pct: number | null;
  picks: { ticker: string; price: number; now: number | null; chg_pct: number | null }[];
}

interface Reversal { ticker: string; price: number | null; grade: string; fresh: boolean }

interface RadarResponse {
  as_of: string;
  intraday: boolean;
  session_progress: number | null;
  light: LightBlock;
  verdict: 'BUY' | 'CAREFUL' | 'WAIT' | 'NONE';
  picks: Stock[];
  sector_note: string | null;
  stocks: Stock[];
  counts: { buyable: number; scanned: number; buy_grade: number; coil: number; rebound: number; momentum: number };
  rules: { hold_sessions: number; stop_pct: number; hold_until: string; buy_min_score: number; buy_min_pwin_pct: number };
  /** DSE's hours today (they change through the year): closing call and the last-half-hour window. */
  clock?: { closing_call: string; window: string; close: string };
  track_record: TrackRecord | null;
  model: { trained_through: string | null };
  recent: RecentDay[];
  reversals: Reversal[];
  email_on: boolean;
}

const LIGHT_UI: Record<Light, { box: string; text: string; dot: string; emoji: string }> = {
  GREEN: { box: 'bg-emerald-950/40 border-emerald-600', text: 'text-emerald-300', dot: 'bg-emerald-500', emoji: '🟢' },
  AMBER: { box: 'bg-amber-950/40 border-amber-600', text: 'text-amber-300', dot: 'bg-amber-500', emoji: '🟡' },
  RED: { box: 'bg-red-950/40 border-red-600', text: 'text-red-300', dot: 'bg-red-500', emoji: '🔴' },
};

const SETUP_UI: Record<Setup, { label: string; cls: string; tip: string }> = {
  COIL: { label: '🌀 Coil', cls: 'bg-fuchsia-900/50 text-fuchsia-300 border-fuchsia-700/60', tip: 'Tight, quiet base above its long-term average' },
  REBOUND: { label: '↩ Rebound', cls: 'bg-teal-900/50 text-teal-300 border-teal-700/60', tip: 'Fell a long way and is sitting near its lows' },
  MOMENTUM: { label: '⚡ Momentum', cls: 'bg-indigo-900/50 text-indigo-300 border-indigo-700/60', tip: 'Already in an up-trend' },
  OTHER: { label: 'Mixed', cls: 'bg-gray-700/60 text-gray-300 border-gray-600', tip: 'Does not fit one shape' },
};

const pct = (v: number | null | undefined, d = 1) =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`;
const tone = (v: number | null | undefined) =>
  v == null ? 'text-gray-500' : v >= 0 ? 'text-emerald-400' : 'text-red-400';
const money = (v: number | null) =>
  v == null ? '—' : v >= 1e7 ? `${(v / 1e7).toFixed(1)} cr` : `${Math.round(v / 1e5)} lakh`;
const niceDate = (d: string) => {
  const t = new Date(`${d}T00:00:00`);
  return Number.isNaN(t.getTime()) ? d : t.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
};

function Spark({ data }: { data: number[] }) {
  if (!data || data.length < 2) return <span className="text-gray-600 text-xs">—</span>;
  const w = 84, h = 26, pad = 2;
  const min = Math.min(...data), max = Math.max(...data);
  const rng = max - min || 1;
  const pts = data
    .map((v, i) => `${(pad + (i / (data.length - 1)) * (w - 2 * pad)).toFixed(1)},${(pad + (1 - (v - min) / rng) * (h - 2 * pad)).toFixed(1)}`)
    .join(' ');
  const up = data[data.length - 1] >= data[0];
  return (
    <svg width={w} height={h} className="overflow-visible">
      <polyline points={pts} fill="none" stroke={up ? '#34d399' : '#f87171'} strokeWidth={1.5} />
    </svg>
  );
}

function ScoreBar({ score }: { score: number }) {
  const cls = score >= 90 ? 'bg-emerald-500' : score >= 70 ? 'bg-lime-500' : score >= 50 ? 'bg-yellow-500' : 'bg-gray-500';
  return (
    <div className="flex items-center gap-2">
      <div className="w-14 h-1.5 bg-gray-700 rounded overflow-hidden">
        <div className={`h-full ${cls}`} style={{ width: `${Math.max(2, Math.min(100, score))}%` }} />
      </div>
      <span className="text-gray-200 font-bold tabular-nums">{score.toFixed(0)}</span>
    </div>
  );
}

function SetupTag({ setup }: { setup: Setup }) {
  const s = SETUP_UI[setup] ?? SETUP_UI.OTHER;
  return (
    <span title={s.tip} className={`text-[10px] border px-1.5 py-0.5 rounded font-bold whitespace-nowrap ${s.cls}`}>
      {s.label}
    </span>
  );
}

type Filter = 'ALL' | 'BUY' | Setup;

export default function RadarPage() {
  // useSearchParams needs a Suspense boundary on a statically rendered page.
  return (
    <Suspense fallback={<main className="min-h-screen bg-gray-900 text-gray-500 p-8 text-sm">Loading…</main>}>
      <RadarInner />
    </Suspense>
  );
}

function RadarInner() {
  const { isAdmin } = useAuth();
  const params = useSearchParams();
  const [data, setData] = useState<RadarResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Old /coils, /rebounds, /momentum links land here with ?setup=… — read from
  // the router (window.location still holds the OLD url during a redirect).
  const [filter, setFilter] = useState<Filter>(() => {
    const want = params.get('setup')?.toUpperCase();
    return want === 'COIL' || want === 'REBOUND' || want === 'MOMENTUM' ? want : 'ALL';
  });
  const [sector, setSector] = useState('ALL');
  const [search, setSearch] = useState('');
  const [active, setActive] = useState<string | null>(null);
  // Nothing that shows `capital` renders before the first fetch, so reading the
  // browser in the initialiser cannot cause a hydration mismatch.
  const [capital, setCapital] = useState(() =>
    (typeof window === 'undefined' ? '' : localStorage.getItem('dse_capital') || ''));
  const [emailMsg, setEmailMsg] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  // `silent` = a background poll: refresh without the spinner or clobbering a
  // visible error. The backend caches on a data fingerprint, so between scrapes
  // these polls are a cheap cache hit.
  // A failed visible load retries itself (5 s, 10 s, 20 s) — e.g. the backend
  // restarting on a deploy — instead of showing the error until the next poll.
  const load = async (silent: boolean, attempt = 0) => {
    try {
      const res = await axios.get<RadarResponse>(`${API_URL}/api/radar`, { timeout: 45000 });
      setData(res.data);
      setError(null);                 // a background poll that works also clears an old error
      setLoading(false);
    } catch {
      if (!silent) {
        if (attempt < 3) {
          setError('Could not load the Buy Radar — trying again…');
          setTimeout(() => void load(false, attempt + 1), 5000 * 2 ** attempt);
          return;
        }
        setError('Could not load the Buy Radar.');
      }
    }
    if (!silent) setLoading(false);
  };
  const refresh = () => { setLoading(true); setError(null); void load(false); };

  useEffect(() => {
    void load(false);
    const id = setInterval(() => void load(true), 60000);
    return () => clearInterval(id);
  }, []);

  const saveCapital = (v: string) => {
    const clean = v.replace(/[^0-9]/g, '');
    setCapital(clean);
    localStorage.setItem('dse_capital', clean);
  };

  const emailNow = () => {
    setEmailMsg('Sending…');
    axios
      .post(`${API_URL}/api/radar/email-now`)
      .then(() => setEmailMsg('Sent — check your inbox.'))
      .catch((e) => setEmailMsg(e?.response?.data?.detail || 'Could not send the email.'));
  };

  const picks = useMemo(() => data?.picks ?? [], [data]);
  const stocks = useMemo(() => data?.stocks ?? [], [data]);
  const light = data?.light;
  const ui = light ? LIGHT_UI[light.state] : LIGHT_UI.AMBER;
  const buyOn = data?.verdict === 'BUY';
  const tr = data?.track_record ?? null;
  const cap = Number(capital) || 0;
  const perStock = cap > 0 && picks.length > 0 ? cap / picks.length : 0;

  const sectors = useMemo(() => {
    const m = new Map<string, number>();
    for (const s of stocks) m.set(s.sector || 'Unknown', (m.get(s.sector || 'Unknown') || 0) + 1);
    return [...m.entries()].sort((a, b) => b[1] - a[1]);
  }, [stocks]);

  const rows = useMemo(() => {
    const q = search.trim().toUpperCase();
    let out = stocks;
    if (filter === 'BUY') out = out.filter((s) => s.pos != null);
    else if (filter !== 'ALL') out = out.filter((s) => s.setup === filter);
    if (sector !== 'ALL') out = out.filter((s) => (s.sector || 'Unknown') === sector);
    if (q) out = out.filter((s) => s.ticker.includes(q));
    return out;
  }, [stocks, filter, sector, search]);
  const shown = showAll || filter !== 'ALL' || search || sector !== 'ALL' ? rows : rows.slice(0, 40);
  const reversalSet = useMemo(() => new Set((data?.reversals ?? []).map((r) => r.ticker)), [data]);

  return (
    <main className="min-h-screen bg-gray-900 text-gray-100 p-4 md:p-8">
      <header className="mb-5 flex flex-col md:flex-row justify-between items-start md:items-center border-b border-gray-700 pb-4 gap-4">
        <div>
          <h1 className="text-3xl font-bold text-emerald-300 flex items-center gap-2">
            <Crosshair className="w-8 h-8" /> Buy Radar
          </h1>
          <p className="text-gray-500 text-sm">One list. What to buy today — and when not to buy at all.</p>
        </div>
        <div className="flex gap-3 flex-wrap items-center text-sm">
          {data && (
            <span className="text-gray-500">
              as of {data.as_of}
              {data.intraday && (
                <span className="ml-2 text-[10px] bg-red-600 text-white px-1.5 py-0.5 rounded font-bold align-middle"
                  title={`Session in progress — the list can still change. The closing call (~${data.clock?.closing_call ?? '1:50 PM'}) is the one to act on.`}>
                  LIVE {data.session_progress != null ? `${Math.round(data.session_progress * 100)}%` : ''}
                </span>
              )}
            </span>
          )}
          {isAdmin && data?.email_on && (
            <button onClick={emailNow} className="bg-gray-700 hover:bg-gray-600 px-3 py-1.5 rounded flex items-center gap-2 transition">
              <Mail className="w-4 h-4" /> Email me this list
            </button>
          )}
          <button onClick={refresh} className="bg-blue-600 hover:bg-blue-700 px-3 py-1.5 rounded flex items-center gap-2 transition">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </button>
        </div>
      </header>

      {emailMsg && <div className="mb-3 text-xs text-sky-300">{emailMsg}</div>}
      {error && <div className="mb-4 bg-red-950/40 border border-red-700 rounded p-3 text-sm text-red-300">{error}</div>}
      {loading && !data && <div className="text-gray-500 text-sm">Scanning the market…</div>}

      {data && light && (
        <>
          {/* 1 — THE MARKET LIGHT */}
          <section className={`mb-5 border rounded-lg p-4 ${ui.box}`}>
            <div className="flex flex-col lg:flex-row lg:items-start gap-4">
              <div className="flex-1">
                <div className={`text-2xl font-bold ${ui.text}`}>{ui.emoji} {light.title}</div>
                <p className="text-sm text-gray-300 mt-1 max-w-2xl">{light.note}</p>
                <div className="mt-3 space-y-1">
                  {light.checks.map((c) => (
                    <div key={c.label} className="flex items-start gap-2 text-xs">
                      {c.ok ? <Check className="w-3.5 h-3.5 text-emerald-400 mt-0.5 shrink-0" /> : <XIcon className="w-3.5 h-3.5 text-red-400 mt-0.5 shrink-0" />}
                      <span className="text-gray-200">{c.label}</span>
                      <span className="text-gray-500">— {c.detail}</span>
                    </div>
                  ))}
                  <div className="text-[10px] text-gray-500 pt-1">Green needs one of the first two, plus the third.</div>
                </div>
              </div>
              <div className="lg:w-72">
                <div className="text-[10px] text-gray-500 mb-1">Last {light.history.length} sessions</div>
                <div className="flex gap-0.5">
                  {light.history.map((h) => (
                    <div key={h.date} title={`${h.date}: ${h.state}`} className={`h-5 flex-1 rounded-sm ${LIGHT_UI[h.state].dot}`} />
                  ))}
                </div>
                <div className="text-[10px] text-gray-500 mt-2 leading-relaxed">
                  🟢 buy · 🟡 careful · 🔴 no new buys. The same stocks lost money when bought on 🟡 or 🔴 days.
                </div>
              </div>
            </div>
          </section>

          {/* Reversal signals firing right now (also emailed the moment they fire) */}
          {data.reversals.length > 0 && (
            <section className="mb-5 border border-violet-600 bg-violet-950/30 rounded-lg p-3 text-sm">
              <b className="text-violet-300">🚨 Reversal signal{data.reversals.length > 1 ? 's' : ''} on now:</b>{' '}
              {data.reversals.map((r) => (
                <button key={r.ticker} onClick={() => setActive(r.ticker)}
                  className="ml-1 text-xs bg-violet-800/60 hover:bg-violet-700 text-violet-100 px-2 py-0.5 rounded">
                  {r.ticker} · {r.price} · Grade {r.grade}
                </button>
              ))}
              <span className="text-gray-500 text-xs ml-2">Full details on the Dashboard → Reversals.</span>
            </section>
          )}

          {/* 2 — THE BUY LIST */}
          <section className="mb-6">
            <div className="flex flex-wrap items-end justify-between gap-3 mb-2">
              <h2 className={`text-xl font-bold ${ui.text}`}>
                {buyOn ? `Buy today — ${picks.length} stock${picks.length === 1 ? '' : 's'}`
                  : data.verdict === 'NONE' ? 'Nothing is strong enough to buy today'
                  : picks.length ? `Watch only — do not buy yet (${picks.length})`
                  : 'No new buys today'}
              </h2>
              {buyOn && (
                <label className="text-xs text-gray-400 flex items-center gap-2">
                  Money to split (Tk)
                  <input value={capital} onChange={(e) => saveCapital(e.target.value)} placeholder="e.g. 100000" inputMode="numeric"
                    className="bg-gray-900 border border-gray-700 focus:border-emerald-500 outline-none rounded px-2 py-1 text-white w-28" />
                </label>
              )}
            </div>
            {data.verdict === 'NONE' && (
              <p className="text-sm text-gray-400">The light is green, but no stock clears both bars today. That is a result too — keep your cash.</p>
            )}
            {buyOn && data.sector_note && <p className="text-xs text-amber-400 mb-2">⚠ {data.sector_note}</p>}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {picks.map((p) => (
                <button key={p.ticker} onClick={() => setActive(p.ticker)} title="Click for the full analysis"
                  className={`min-w-0 text-left border rounded-lg p-3 transition hover:bg-gray-800 ${buyOn ? 'bg-gray-800/60 border-emerald-700/60' : 'bg-gray-800/30 border-gray-700 opacity-80'}`}>
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="text-gray-500 text-sm">{p.pos}.</span>
                      <span className="text-lg font-bold text-emerald-300 truncate">{p.ticker}</span>
                      {p.strongest && buyOn && <span className="text-[9px] bg-emerald-600 text-white px-1 py-0.5 rounded font-bold">STRONGEST</span>}
                      {reversalSet.has(p.ticker) && <span className="text-[9px] bg-violet-600 text-white px-1 py-0.5 rounded font-bold">REVERSAL</span>}
                      {p.flags.map((f) => <span key={f} className="text-[9px] bg-red-900/70 text-red-200 px-1 py-0.5 rounded">{f}</span>)}
                    </div>
                    <Spark data={p.spark} />
                  </div>
                  <div className="flex items-center gap-2 mt-1 text-sm">
                    <span className="font-bold text-gray-100">{p.price} Tk</span>
                    <span className={`text-xs ${tone(p.day_pct)}`}>{pct(p.day_pct)} today</span>
                    <SetupTag setup={p.setup} />
                  </div>
                  <div className="text-[11px] text-gray-500 mt-1">
                    Score {p.score.toFixed(0)} · win chance {p.win_pct?.toFixed(0) ?? '—'}% · {p.sector || '—'} · trades {money(p.turnover20)}/day
                  </div>
                  <ul className="mt-2 text-xs text-gray-300 space-y-0.5">
                    {p.why.slice(0, 3).map((w) => <li key={w}>• {w}</li>)}
                    {p.caution && <li className="text-amber-400">⚠ {p.caution}</li>}
                  </ul>
                  <div className="mt-2 text-[11px] text-gray-400 border-t border-gray-700 pt-2">
                    Stop <b className="text-red-300">{p.stop}</b> (−{data.rules.stop_pct}%) · hold until <b className="text-gray-200">{niceDate(p.hold_until)}</b>
                    {buyOn && perStock > 0 && (
                      <div className="text-emerald-300 mt-0.5">
                        ≈ {Math.floor(perStock / p.price).toLocaleString()} shares (Tk {Math.round(perStock).toLocaleString()})
                      </div>
                    )}
                  </div>
                </button>
              ))}
            </div>
          </section>

          {/* 3 — HOW TO TRADE IT + HONEST NUMBERS */}
          <section className="mb-6 grid gap-4 lg:grid-cols-2">
            <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-4 text-sm">
              <div className="font-bold text-gray-200 mb-2">How to trade it</div>
              <ul className="space-y-1.5 text-gray-300 text-xs leading-relaxed">
                <li>🟢 <b>Buy only on green days</b>, and only stocks on the buy list.</li>
                <li>⚖️ <b>Same amount in each.</b> Can&apos;t buy them all? Start from the top.</li>
                <li>🕐 <b>Best time: {data.clock?.window ?? '1:50–2:20 PM'}</b> (the closing call), or the next morning.</li>
                <li>⏳ <b>Hold about {data.rules.hold_sessions} trading days</b> (~6 weeks). Let winners run.</li>
                <li>🛑 <b>Sell early only at the stop</b> (−{data.rules.stop_pct}%).</li>
                <li>📅 <b>Add each buy on the dashboard.</b> It tracks the sell date, target and stop, and emails you.</li>
                <li>🐜 These are mostly <b>small stocks</b>. Keep each buy small next to its daily trading.</li>
              </ul>
              <div className="mt-3 text-[11px] text-gray-500 leading-relaxed">
                <b>Buy-grade</b> = score in today&apos;s top {100 - data.rules.buy_min_score}% <b>and</b> win chance ≥ {data.rules.buy_min_pwin_pct}%.
                No cap on how many. Z-category stocks are never on the list.
                {data.email_on && <> You get an email at ~10:35 AM, when new names join, at ~1:35 PM, and the moment a reversal signal fires.</>}
              </div>
            </div>

            {tr && (
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-4 text-sm">
                <div className="font-bold text-gray-200 mb-2">Honest numbers <span className="text-gray-500 font-normal text-xs">— tested 2018–2026 on data the model never saw, after 1% costs</span></div>
                <div className="grid grid-cols-3 gap-2 text-center">
                  <div className="bg-gray-900/60 rounded p-2">
                    <div className="text-xl font-bold text-emerald-300">{tr.buys.win?.toFixed(1)}%</div>
                    <div className="text-[10px] text-gray-500">of buy-list trades made money</div>
                  </div>
                  <div className="bg-gray-900/60 rounded p-2">
                    <div className="text-xl font-bold text-emerald-300">{pct(tr.buys.avg)}</div>
                    <div className="text-[10px] text-gray-500">average per trade</div>
                  </div>
                  <div className="bg-gray-900/60 rounded p-2">
                    <div className="text-xl font-bold text-red-300">{pct(tr.market.avg)}</div>
                    <div className="text-[10px] text-gray-500">a random stock</div>
                  </div>
                </div>
                <ul className="mt-3 space-y-1 text-xs text-gray-300">
                  <li>• Average winner <b className="text-emerald-300">{pct(tr.buys.avg_win, 0)}</b>, average loser <b className="text-red-300">{pct(tr.buys.avg_loss, 0)}</b>.</li>
                  <li>• First 5 on the list: <b>{pct(tr.buys_first5.avg)}</b> per trade.</li>
                  <li>• Same stocks on 🟡 days: <b className={tone(tr.buys_amber.avg)}>{pct(tr.buys_amber.avg)}</b> · on 🔴 days: <b className={tone(tr.buys_red.avg)}>{pct(tr.buys_red.avg)}</b>.</li>
                  <li>• With a tight −7% stop and +10% target instead: only <b>{pct(tr.buys_tight_stop.avg)}</b>. Patience is the edge.</li>
                  <li>• A {tr.portfolio10.slots}-stock portfolio test: <b>{pct(tr.portfolio10.cagr)}</b> a year, worst fall <b className="text-red-300">{tr.portfolio10.max_dd.toFixed(0)}%</b>.</li>
                  <li>• A buy list shows up on about <b>{tr.days_with_buys_pct.toFixed(0)}%</b> of days, usually ~{tr.per_day.median.toFixed(0)} names.</li>
                </ul>
                <div className="mt-3 flex flex-wrap gap-1">
                  {tr.by_year.filter((y) => y.buys.n > 0).map((y) => (
                    <span key={y.year} title={`${y.year}: buy list ${pct(y.buys.avg)} (${y.buys.win}% won) · any stock ${pct(y.market.avg)}`}
                      className={`text-[10px] px-1.5 py-0.5 rounded border ${(y.buys.avg ?? 0) >= 0 ? 'bg-emerald-900/40 text-emerald-300 border-emerald-800' : 'bg-red-900/40 text-red-300 border-red-800'}`}>
                      {y.year} {pct(y.buys.avg)}
                    </span>
                  ))}
                </div>
                <div className="mt-2 text-[11px] text-gray-500">An edge, not a promise: about half the trades lose, and some whole years lose.</div>
              </div>
            )}
          </section>

          {/* 4 — EVERYTHING, RANKED */}
          <section className="mb-6">
            <div className="mb-2 flex items-center justify-between flex-wrap gap-2 text-xs">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-gray-400 font-bold text-sm mr-1">All stocks, ranked</span>
                {([
                  ['ALL', `All (${stocks.length})`],
                  ['BUY', `★ Buy list (${picks.length})`],
                  ['COIL', `🌀 Coil (${data.counts.coil})`],
                  ['REBOUND', `↩ Rebound (${data.counts.rebound})`],
                  ['MOMENTUM', `⚡ Momentum (${data.counts.momentum})`],
                ] as [Filter, string][]).map(([key, label]) => (
                  <button key={key} onClick={() => setFilter(key)}
                    className={`px-2 py-1 rounded border transition ${filter === key ? 'bg-emerald-800 text-emerald-100 border-emerald-600' : 'bg-gray-800 text-gray-400 border-gray-700 hover:bg-gray-700'}`}>
                    {label}
                  </button>
                ))}
              </div>
              <div className="flex items-center gap-2 flex-wrap">
                <div className="relative">
                  <Search className="w-3.5 h-3.5 text-gray-500 absolute left-2 top-1/2 -translate-y-1/2" />
                  <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="find ticker…"
                    className="bg-gray-900 border border-gray-700 focus:border-emerald-500 outline-none rounded pl-7 pr-2 py-1 text-white w-32 placeholder-gray-600" />
                </div>
                <select value={sector} onChange={(e) => setSector(e.target.value)}
                  className="bg-gray-800 text-gray-200 rounded px-2 py-1 border border-gray-700 max-w-[180px]">
                  <option value="ALL">All sectors</option>
                  {sectors.map(([s, n]) => <option key={s} value={s}>{s} ({n})</option>)}
                </select>
              </div>
            </div>
            <div className="overflow-x-auto bg-gray-800/40 border border-gray-700 rounded-lg">
              <table className="text-left text-sm min-w-[980px] w-full">
                <thead>
                  <tr className="text-gray-500 text-xs border-b border-gray-700">
                    <th className="p-2 pl-3">#</th>
                    <th className="p-2">TICKER</th>
                    <th className="p-2" title="0-100: where this stock ranks among today's buyable stocks">SCORE</th>
                    <th className="p-2 text-right" title="The model's chance this trade ends in profit after 30 sessions">WIN %</th>
                    <th className="p-2">TYPE</th>
                    <th className="p-2 text-right">PRICE</th>
                    <th className="p-2">60 DAYS</th>
                    <th className="p-2 text-right" title="Distance below its 1-year high">VS HIGH</th>
                    <th className="p-2 text-right">3 MONTHS</th>
                    <th className="p-2">WHAT THE MODEL LIKES</th>
                  </tr>
                </thead>
                <tbody>
                  {shown.map((s) => (
                    <tr key={s.ticker} onClick={() => setActive(s.ticker)} title="Click for the full analysis"
                      className={`border-b border-gray-700/50 hover:bg-emerald-900/10 transition cursor-pointer ${s.pos != null && buyOn ? 'bg-emerald-950/20' : ''}`}>
                      <td className="p-2 pl-3 text-gray-500 text-xs">{s.rank}</td>
                      <td className="p-2 font-bold text-emerald-300 whitespace-nowrap">
                        {s.ticker}
                        {s.pos != null && buyOn && <span className="ml-1.5 text-[9px] bg-emerald-600 text-white px-1 py-0.5 rounded align-middle">BUY</span>}
                        {s.verdict === 'NEAR' && <span className="ml-1.5 text-[9px] bg-gray-600 text-gray-100 px-1 py-0.5 rounded align-middle" title="Top-ranked, but its win chance is under the bar">NEAR</span>}
                        {s.verdict === 'SKIP_Z' && <span className="ml-1.5 text-[9px] bg-red-900 text-red-200 px-1 py-0.5 rounded align-middle" title="Z-category — never on the buy list">Z · SKIP</span>}
                        {reversalSet.has(s.ticker) && <span className="ml-1.5 text-[9px] bg-violet-600 text-white px-1 py-0.5 rounded align-middle">REVERSAL</span>}
                        <div className="text-[10px] text-gray-500 font-normal max-w-[150px] truncate">{s.sector || '—'}</div>
                      </td>
                      <td className="p-2"><ScoreBar score={s.score} /></td>
                      <td className={`p-2 text-right tabular-nums ${(s.win_pct ?? 0) >= data.rules.buy_min_pwin_pct ? 'text-emerald-300' : 'text-gray-400'}`}>{s.win_pct?.toFixed(0) ?? '—'}%</td>
                      <td className="p-2"><SetupTag setup={s.setup} /></td>
                      <td className="p-2 text-right whitespace-nowrap">
                        <span className="text-gray-100 font-bold">{s.price}</span>
                        <div className={`text-[10px] ${tone(s.day_pct)}`}>{pct(s.day_pct)}</div>
                      </td>
                      <td className="p-2"><Spark data={s.spark} /></td>
                      <td className="p-2 text-right text-gray-300 tabular-nums">{pct(s.below_high_pct, 0)}</td>
                      <td className={`p-2 text-right tabular-nums ${tone(s.ret60_pct)}`}>{pct(s.ret60_pct, 0)}</td>
                      <td className="p-2 text-xs text-gray-400 max-w-[300px]">{s.why.slice(0, 2).join(' · ') || '—'}</td>
                    </tr>
                  ))}
                  {shown.length === 0 && (
                    <tr><td colSpan={10} className="py-8 text-center text-gray-600">No stocks match.</td></tr>
                  )}
                </tbody>
              </table>
            </div>
            {shown.length < rows.length && (
              <button onClick={() => setShowAll(true)} className="mt-2 text-xs text-emerald-300 underline hover:text-emerald-200">
                Show all {rows.length}
              </button>
            )}
          </section>

          {/* 5 — PAST LISTS (live record) */}
          {data.recent.length > 0 && (
            <section className="mb-6">
              <div className="text-sm font-bold text-gray-400 mb-2">Past buy lists — how they are doing now</div>
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg divide-y divide-gray-700/60">
                {data.recent.map((d) => (
                  <div key={d.day} className="p-2.5 flex flex-wrap items-center gap-2 text-xs">
                    <span className="text-gray-300 w-24">{niceDate(d.day)}</span>
                    <span className={`w-2.5 h-2.5 rounded-full ${d.light ? LIGHT_UI[d.light].dot : 'bg-gray-600'}`} title={d.light ?? ''} />
                    <span className={`w-14 font-bold ${tone(d.avg_pct)}`}>{pct(d.avg_pct)}</span>
                    {d.picks.length === 0 && <span className="text-gray-600">no buys</span>}
                    {d.picks.map((p) => (
                      <span key={p.ticker} className="bg-gray-900/70 border border-gray-700 rounded px-1.5 py-0.5">
                        {p.ticker} <span className={tone(p.chg_pct)}>{pct(p.chg_pct)}</span>
                      </span>
                    ))}
                  </div>
                ))}
              </div>
              <div className="text-[11px] text-gray-600 mt-1">Move since the list-day close. Lists made on 🟡/🔴 days were watch-only.</div>
            </section>
          )}

          {/* Why one page */}
          <section className="text-xs text-gray-500 leading-relaxed border-t border-gray-800 pt-4">
            <b className="text-gray-400">Why one page instead of Coiled Springs, Rebounds and Momentum?</b> All three were tested the same way
            (buy next day, hold 30 sessions, −15% stop, after costs, 2019–2026). Per trade: Coiled Springs <b>−0.4%</b>, Rebounds <b>−0.6%</b>,
            Momentum list <b>−0.5%</b> — about the same as picking any stock at random (<b>−0.9%</b>), and their scores did not rank winners.
            Only the Momentum ⚡ buy setup had an edge (<b>+2.2%</b>), but it lost money in 4 of 8 years.
            Their ideas (tight base, fall-and-turn, trend) are now inputs to one model, and each stock keeps a type tag.
            Model trained through {data.model.trained_through ?? '—'} · {data.counts.buyable} buyable stocks scanned.
          </section>
        </>
      )}

      {active && <FullAnalysisModal apiUrl={API_URL} ticker={active} onClose={() => setActive(null)} />}
    </main>
  );
}
