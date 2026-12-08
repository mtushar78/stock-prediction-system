import { Bell } from 'lucide-react';
import { PortfolioItem } from '../types';
import { niceDate, planColor } from './sellPlan';

interface PortfolioDetailModalProps {
  item: PortfolioItem;
  onSetDate: (ticker: string) => void;
  onClose: () => void;
}

// Tested 2018–2026, average per trade after costs (exit_plan_study.py).
const TESTED: Record<string, string> = {
  RADAR: 'Buy Radar buys: this plan made +4.0% per trade. The old −7% / trailing-stop rules: +0.3%.',
  REVERSAL: 'Reversal buys: this plan made +2.5% per trade. Without the date and market rules: +2.0%.',
  OWN: 'Any stock: this plan made +0.3% per trade. The old −7% / trailing-stop rules: −0.7%.',
};

export default function PortfolioDetailModal({ item, onSetDate, onClose }: PortfolioDetailModalProps) {
  const plan = item.plan;
  const up = item.profit_pct >= 0;

  return (
    <div className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/80" onClick={onClose}>
      <div
        className="bg-gray-950 border border-blue-500/50 rounded-lg p-6 shadow-2xl w-[92vw] max-w-[520px] max-h-[92vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between mb-4 border-b border-gray-700 pb-3">
          <div>
            <h3 className="text-lg font-bold text-blue-400">{item.ticker}</h3>
            <div className="text-xs text-gray-500">
              Sell plan{plan ? ` · ${plan.setup_label}` : ''} · bought {niceDate(item.purchase_date)}
            </div>
          </div>
          <button onClick={onClose} className="text-gray-500 hover:text-gray-300 text-2xl font-bold">×</button>
        </div>

        <div className="space-y-4 text-sm">
          {/* P/L */}
          <div className={`p-4 rounded border-2 flex items-end justify-between ${up ? 'bg-green-900/20 border-green-600' : 'bg-red-900/20 border-red-600'}`}>
            <div>
              <div className="text-xs text-gray-400 mb-1">Profit / loss now</div>
              <div className={`text-3xl font-bold ${up ? 'text-green-400' : 'text-red-400'}`}>
                {up ? '+' : ''}{item.profit_pct.toFixed(2)}%
              </div>
            </div>
            <div className="text-right text-xs text-gray-400">
              <div className={`text-lg font-bold ${up ? 'text-green-400' : 'text-red-400'}`}>
                {up ? '+' : ''}{item.profit_amount.toFixed(0)} BDT
              </div>
              <div>Bought {item.buy_price.toFixed(2)} · now {item.current_price.toFixed(2)} · {item.quantity} shares</div>
            </div>
          </div>

          {plan ? (
            <>
              {/* What to do */}
              <div className="bg-gray-900 border border-gray-700 p-4 rounded">
                <div className={`font-bold ${planColor(plan)}`}>{plan.label}</div>
                <div className="text-xs text-gray-300 mt-1 leading-relaxed">{plan.reason}</div>
              </div>

              {/* Target / Stop / Date */}
              <div className="grid grid-cols-3 gap-2">
                <div className="bg-gray-900 p-3 rounded">
                  <div className="text-gray-500 text-xs">🎯 Target</div>
                  <div className="text-amber-300 font-bold text-lg">
                    {plan.target_price != null ? plan.target_price.toFixed(1) : '—'}
                  </div>
                  <div className="text-[11px] text-gray-500">
                    {plan.target_price == null ? 'plan ended'
                      : plan.target_reached ? 'reached'
                      : `${(plan.to_target_pct ?? 0) >= 0 ? '+' : ''}${(plan.to_target_pct ?? 0).toFixed(1)}% from now`}
                  </div>
                </div>
                <div className="bg-gray-900 p-3 rounded">
                  <div className="text-gray-500 text-xs">🛑 Stop</div>
                  <div className="text-red-400 font-bold text-lg">{plan.stop_price.toFixed(1)}</div>
                  <div className="text-[11px] text-gray-500">−{plan.stop_pct}% from your buy</div>
                </div>
                <div className="bg-gray-900 p-3 rounded">
                  <div className="text-gray-500 text-xs">📅 {plan.ended ? 'Plan ended' : 'Hold until'}</div>
                  <div className={`font-bold text-lg ${plan.ended ? 'text-gray-400' : 'text-white'}`}>
                    {niceDate(plan.ended ? plan.ended.date : plan.hold_until)}
                  </div>
                  <div className="text-[11px] text-gray-500">
                    {plan.ended ? 'sell, or set your own date'
                      : plan.sessions_left === 0 ? 'today'
                      : `${plan.sessions_left} sessions left`}
                    {plan.extended > 0 ? ` · moved ${plan.extended}×` : ''}
                  </div>
                </div>
              </div>

              {/* My date */}
              <div className="bg-purple-900/20 border border-purple-700/60 p-3 rounded flex items-center justify-between gap-3">
                <div className="text-xs">
                  <div className="text-purple-300 font-bold flex items-center gap-1"><Bell className="w-3.5 h-3.5" /> My sell date</div>
                  <div className="text-gray-300 mt-0.5">
                    {plan.my_date
                      ? <>{niceDate(plan.my_date)}{plan.my_due ? <span className="text-amber-300"> · it is here</span> : ''}</>
                      : 'Not set. Pick a date and get an alert + email that day.'}
                  </div>
                </div>
                <button
                  onClick={() => onSetDate(item.ticker)}
                  className="shrink-0 bg-purple-600 hover:bg-purple-700 text-white text-xs font-bold px-3 py-1.5 rounded transition"
                >
                  {plan.my_date ? 'Change' : 'Set date'}
                </button>
              </div>

              {/* Rules */}
              <div className="bg-blue-900/20 border border-blue-800 p-4 rounded">
                <div className="text-xs font-bold text-blue-300 mb-2">HOW THIS PLAN WORKS</div>
                <ul className="text-xs text-gray-300 space-y-1.5 leading-relaxed">
                  <li>📅 <b>Date:</b> {plan.rules.hold} trading days after you buy. Still strong that day → it moves {plan.rules.ext} days later (max {plan.rules.max}).</li>
                  {plan.kind === 'BOUNCE'
                    ? <li>🎯 <b>Target:</b> +{plan.rules.target}% on your buy price. Sell when it gets there.</li>
                    : <li>🎯 <b>Target:</b> {plan.rules.target}% above the 20-day average. It moves every day. After a close above it, sell on the first lower close.</li>}
                  <li>🛑 <b>Stop:</b> −{plan.rules.stop}% from your buy price. Sell if it touches it.</li>
                  <li>🔴 <b>Market:</b> red light {plan.rules.red_run} days in a row → sell.</li>
                </ul>
                <div className="text-[11px] text-gray-500 mt-3 leading-relaxed">
                  Tested 2018–2026, after costs. {TESTED[plan.setup] || TESTED.OWN}
                  {plan.kind !== 'BOUNCE' && ' Closer targets tested worse, so this one is far on purpose.'}
                </div>
                {plan.price_adjusted && (
                  <div className="text-[11px] text-amber-300/90 mt-2">
                    This stock had a bonus or split since you bought. Target and stop are on today&apos;s price scale.
                  </div>
                )}
              </div>

              {/* Timeline */}
              {plan.events.length > 0 && (
                <div className="bg-gray-900 p-4 rounded">
                  <div className="text-xs font-bold text-gray-400 mb-2">SO FAR</div>
                  <ul className="space-y-1.5 text-xs">
                    {plan.events.map((e, i) => (
                      <li key={i} className="flex gap-2">
                        <span className="text-gray-500 whitespace-nowrap w-24 shrink-0">{niceDate(e.date)}</span>
                        <span className="text-gray-300">{e.text}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          ) : (
            <div className="bg-gray-900 p-4 rounded text-xs text-gray-400">
              No sell plan yet for this stock — it needs price history.
            </div>
          )}

          {/* Today */}
          <div className="bg-gray-900 p-4 rounded">
            <div className="text-xs font-bold text-gray-400 mb-2">TODAY</div>
            <div className="space-y-1 text-xs">
              <div className="flex justify-between">
                <span className="text-gray-400">Volume</span>
                <span className="text-white">{item.volume.toLocaleString()} ({item.rvol.toFixed(2)}× normal)</span>
              </div>
              {item.rsi != null && (
                <div className="flex justify-between">
                  <span className="text-gray-400">RSI</span>
                  <span className={item.rsi > 70 ? 'text-red-400' : item.rsi < 30 ? 'text-green-400' : 'text-white'}>{item.rsi.toFixed(1)}</span>
                </div>
              )}
              <div className="flex justify-between">
                <span className="text-gray-400">Days held</span>
                <span className="text-white">{item.days_held} days{plan ? ` · ${plan.sessions_held} trading days` : ''}</span>
              </div>
            </div>
          </div>

          <button onClick={onClose} className="w-full bg-blue-600 hover:bg-blue-700 text-white font-bold py-3 rounded transition">
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
