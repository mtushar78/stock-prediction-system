import { useState } from 'react';
import { Bell } from 'lucide-react';
import { PortfolioItem } from '../types';
import { addDays, niceDate, todayDhaka } from './sellPlan';

interface SellDateModalProps {
  item: PortfolioItem;
  onSave: (ticker: string, date: string | null) => Promise<string | null>; // returns an error message, or null
  onClose: () => void;
}

/** Set, change or clear the owner's own sell date for one holding. */
export default function SellDateModal({ item, onSave, onClose }: SellDateModalProps) {
  const today = todayDhaka();
  const plan = item.plan;
  const planDate = plan?.hold_until && !plan.ended && plan.hold_until >= today ? plan.hold_until : null;
  const [date, setDate] = useState<string>(plan?.my_date || planDate || addDays(today, 7));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (value: string | null) => {
    if (value !== null && value < today) { setError('Pick today or a later date.'); return; }
    setSaving(true);
    setError(null);
    const err = await onSave(item.ticker, value);
    setSaving(false);
    if (err) setError(err); else onClose();
  };

  const quick: Array<[string, string]> = [];
  if (planDate) quick.push([`Plan date · ${niceDate(planDate)}`, planDate]);
  quick.push(['+1 week', addDays(today, 7)], ['+2 weeks', addDays(today, 14)], ['+1 month', addDays(today, 30)]);

  return (
    <div className="fixed inset-0 z-[10000] flex items-center justify-center bg-black/80" onClick={onClose}>
      <div
        className="bg-gray-950 border border-purple-500/50 rounded-lg p-5 shadow-2xl w-[90vw] max-w-[400px]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-lg font-bold text-purple-300 flex items-center gap-2">
            <Bell className="w-5 h-5" /> My sell date — {item.ticker}
          </h3>
          <button onClick={onClose} className="text-gray-500 hover:text-gray-300 text-2xl font-bold leading-none">×</button>
        </div>

        <p className="text-xs text-gray-400 mb-3">
          Pick a date. That day you get an alert here and an email.
        </p>

        <input
          type="date"
          value={date}
          min={today}
          onChange={(e) => { setDate(e.target.value); setError(null); }}
          className="w-full bg-gray-900 border border-gray-700 rounded px-3 py-2 text-white text-sm [color-scheme:dark]"
        />

        <div className="flex flex-wrap gap-2 mt-3">
          {quick.map(([label, value]) => (
            <button
              key={label}
              onClick={() => { setDate(value); setError(null); }}
              className={`text-xs px-2 py-1 rounded border transition ${
                date === value ? 'border-purple-400 text-purple-200 bg-purple-900/30' : 'border-gray-700 text-gray-400 hover:border-gray-500'
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {error && <div className="text-xs text-red-400 mt-3">{error}</div>}

        <div className="flex gap-2 mt-4">
          <button
            onClick={() => submit(date || null)}
            disabled={saving || !date}
            className="flex-1 bg-purple-600 hover:bg-purple-700 disabled:bg-gray-700 text-white font-bold py-2 rounded text-sm transition"
          >
            {saving ? 'Saving…' : 'Save'}
          </button>
          {plan?.my_date && (
            <button
              onClick={() => submit(null)}
              disabled={saving}
              className="px-4 border border-gray-600 hover:border-red-500 hover:text-red-300 text-gray-300 py-2 rounded text-sm transition"
            >
              Clear
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
