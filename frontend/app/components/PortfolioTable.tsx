import { PortfolioItem } from '../types';
import { Wallet, AlertCircle, Info, History, Bell } from 'lucide-react';
import { niceDate, planColor } from './sellPlan';

interface PortfolioTableProps {
  portfolio: PortfolioItem[];
  onVolumeClick: (ticker: string, volume: number) => void;
  onHistoryClick: (ticker: string) => Promise<void>;
  onInfoClick: (index: number) => void;
  onPriceInfoClick: (ticker: string, currentPrice: number) => void;
  onSetDate: (ticker: string) => void;
  onRemove: (ticker: string) => void;
  activeModalIndex: number | null;
}

export default function PortfolioTable({
  portfolio,
  onVolumeClick,
  onHistoryClick,
  onInfoClick,
  onPriceInfoClick,
  onSetDate,
  onRemove,
  activeModalIndex
}: PortfolioTableProps) {
  // Aggregate P&L across all holdings.
  const totalInvested = portfolio.reduce((s, it) => s + it.buy_price * it.quantity, 0);
  const totalCost = portfolio.reduce((s, it) => s + (it.total_cost ?? it.buy_price * it.quantity), 0);
  const totalCurrentValue = portfolio.reduce((s, it) => s + it.current_price * it.quantity, 0);
  const totalProfit = portfolio.reduce((s, it) => s + it.profit_amount, 0);
  const totalProfitPct = totalInvested > 0 ? (totalProfit / totalInvested) * 100 : 0;
  const gainPositive = totalProfit >= 0;

  return (
    <section className="bg-gray-800 rounded-lg p-6 border border-gray-700">
      <h2 className="text-xl font-bold mb-1 text-blue-300 flex items-center gap-2">
        <Wallet className="w-6 h-6" /> Current Holdings
        {portfolio.length > 0 && (
          <span className={`ml-auto text-sm font-bold ${gainPositive ? 'text-green-400' : 'text-red-400'}`}>
            {gainPositive ? '+' : ''}{totalProfit.toFixed(0)} BDT
            <span className="text-xs font-normal ml-1">({gainPositive ? '+' : ''}{totalProfitPct.toFixed(2)}%)</span>
          </span>
        )}
      </h2>
      {portfolio.length > 0 && (
        <p className="text-xs text-gray-500 mb-4">
          Each holding has a sell plan: <span className="text-amber-300">target</span>, <span className="text-red-400">stop</span> and a
          {' '}<span className="text-gray-300">hold-until date</span>. Sell at whichever comes first. Updated with every price refresh.
          {' '}<Bell className="inline w-3 h-3 text-purple-400" /> sets your own date.
        </p>
      )}
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="text-gray-500 text-xs border-b border-gray-700">
              <th className="pb-3 pr-4">TICKER</th>
              <th className="pb-3 pr-4">AVG COST</th>
              <th className="pb-3 pr-4">CURRENT</th>
              <th className="pb-3 pr-4" title="Sell price the plan aims for, and the lowest price it allows">TARGET / STOP</th>
              <th className="pb-3 pr-4" title="The plan's sell date, and your own">HOLD UNTIL</th>
              <th className="pb-3 pr-4">STATUS</th>
              <th className="pb-3 pr-4">PROFIT</th>
              <th className="pb-3 pr-4">QTY</th>
              <th className="pb-3 pr-4">TOTAL COST</th>
              <th className="pb-3 pr-4">CURRENT VALUE</th>
              <th className="pb-3 pr-4">VOLUME</th>
              <th className="pb-3">ACTION</th>
            </tr>
          </thead>
          <tbody>
            {portfolio.map((item, i) => {
              const plan = item.plan;
              return (
              <tr key={i} className="border-b border-gray-700/50 hover:bg-gray-700/30 transition">
                <td className="py-3 pr-4">
                  <div className="font-bold flex items-center gap-1">
                    {item.ticker}
                    <button
                      onClick={() => onHistoryClick(item.ticker)}
                      className="inline-flex items-center justify-center hover:text-purple-400 transition-colors"
                      title="Purchase History"
                    >
                      <History className="w-3 h-3 text-purple-400" />
                    </button>
                  </div>
                  <div className="text-xs text-gray-500 whitespace-nowrap" title="Buy date">
                    {item.purchase_date ? niceDate(item.purchase_date) : '—'}
                  </div>
                </td>
                <td className="py-3 pr-4">{item.buy_price.toFixed(2)}</td>
                <td className="py-3 pr-4">
                  <div className="flex items-center gap-2">
                    <span>{item.current_price.toFixed(2)}</span>
                    <button
                      onClick={() => onPriceInfoClick(item.ticker, item.current_price)}
                      className="inline-flex items-center justify-center w-4 h-4 rounded-full hover:bg-gray-700 transition-colors"
                      title="View last 20 days OHLC"
                    >
                      <Info className="w-3.5 h-3.5 text-gray-500 hover:text-emerald-400" />
                    </button>
                  </div>
                </td>
                <td className="py-3 pr-4 whitespace-nowrap">
                  {plan ? (
                    <>
                      <div>
                        <span className="text-amber-300 font-semibold">
                          {plan.target_price != null ? plan.target_price.toFixed(1) : '—'}
                        </span>
                        {plan.target_price != null && (
                          <span className="text-xs text-gray-500 ml-1.5">
                            {plan.target_reached ? 'reached'
                              : `${(plan.to_target_pct ?? 0) >= 0 ? '+' : ''}${(plan.to_target_pct ?? 0).toFixed(0)}% away`}
                          </span>
                        )}
                      </div>
                      <div className="text-xs">
                        <span className="text-gray-500">stop </span>
                        <span className="text-red-400">{plan.stop_price.toFixed(1)}</span>
                      </div>
                    </>
                  ) : <span className="text-gray-600">—</span>}
                </td>
                <td className="py-3 pr-4 whitespace-nowrap">
                  {plan ? (
                    <>
                      <span className={plan.ended ? 'text-gray-500' : 'text-gray-100 font-semibold'}>
                        {niceDate(plan.ended ? plan.ended.date : plan.hold_until)}
                      </span>
                      <div className="text-xs text-gray-500">
                        {plan.ended ? 'plan ended'
                          : plan.sessions_left === 0 ? 'today'
                          : `${plan.sessions_left} sessions left`}
                      </div>
                      <button
                        onClick={() => onSetDate(item.ticker)}
                        className={`mt-0.5 inline-flex items-center gap-1 text-xs transition ${
                          plan.my_due ? 'text-amber-300 font-bold' : plan.my_date ? 'text-purple-300' : 'text-gray-500 hover:text-purple-300'
                        }`}
                        title="Set your own sell date — you get an alert and an email that day"
                      >
                        <Bell className="w-3 h-3" />
                        {plan.my_date ? `Mine: ${niceDate(plan.my_date)}` : 'Set my date'}
                      </button>
                    </>
                  ) : <span className="text-gray-600">—</span>}
                </td>
                <td className="py-3 pr-4 relative whitespace-nowrap">
                  <div className="flex items-center gap-2">
                    <span className={`font-semibold ${planColor(plan)}`}>{plan?.label ?? item.status}</span>
                    <button
                      onClick={() => onInfoClick(i)}
                      className="inline-flex items-center justify-center w-4 h-4 rounded-full hover:bg-gray-700 transition-colors"
                      title="See the full sell plan"
                    >
                      <Info className={`w-3.5 h-3.5 transition-colors ${activeModalIndex === i ? 'text-blue-400' : 'text-gray-500'}`} />
                    </button>
                  </div>
                </td>
                <td className="py-3 pr-4">
                  <span className={item.profit_pct >= 0 ? 'text-green-400' : 'text-red-400'}>
                    {item.profit_pct >= 0 ? '+' : ''}{item.profit_pct.toFixed(2)}%
                  </span>
                </td>
                <td className="py-3 pr-4">{item.quantity}</td>
                <td className="py-3 pr-4">
                  <span className="text-orange-400">{item.total_cost?.toFixed(2) || (item.buy_price * item.quantity).toFixed(2)}</span>
                  <div className="text-xs text-gray-500">
                    +{item.commission_paid?.toFixed(2) || '0.00'} comm
                  </div>
                </td>
                <td className="py-3 pr-4">
                  <span className="text-emerald-400 font-semibold">
                    {(item.current_price * item.quantity).toFixed(2)}
                  </span>
                  <div className={`text-xs ${item.profit_amount >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                    {item.profit_amount >= 0 ? '+' : ''}{item.profit_amount.toFixed(2)}
                  </div>
                </td>
                <td className="py-3 pr-4">
                  <button
                    onClick={() => onVolumeClick(item.ticker, item.volume)}
                    className="flex items-center gap-1 hover:text-cyan-400 transition"
                  >
                    <span className="text-white">{item.volume.toLocaleString()}</span>
                    <AlertCircle className="w-3.5 h-3.5 text-cyan-400" />
                  </button>
                </td>
                <td className="py-3">
                  <button
                    onClick={() => onRemove(item.ticker)}
                    className="text-red-400 hover:text-red-300 text-xs underline"
                    title="Sell this position — the sale is journaled with realized P&L"
                  >
                    Sell
                  </button>
                </td>
              </tr>
              );
            })}
            {portfolio.length === 0 && (
              <tr><td colSpan={12} className="py-6 text-center text-gray-600">
                Portfolio is empty. Add your first trade →
              </td></tr>
            )}
          </tbody>
          {portfolio.length > 0 && (
            <tfoot>
              <tr className="border-t-2 border-gray-600 font-bold">
                <td className="py-3 pr-4 text-gray-300" colSpan={6}>
                  TOTAL <span className="text-gray-500 font-normal">({portfolio.length} holdings)</span>
                </td>
                <td className="py-3 pr-4">
                  <span className={gainPositive ? 'text-green-400' : 'text-red-400'}>
                    {gainPositive ? '+' : ''}{totalProfitPct.toFixed(2)}%
                  </span>
                </td>
                <td className="py-3 pr-4"></td>
                <td className="py-3 pr-4 text-orange-400">{totalCost.toFixed(2)}</td>
                <td className="py-3 pr-4 text-emerald-400">{totalCurrentValue.toFixed(2)}</td>
                <td className="py-3 pr-4" colSpan={2}></td>
              </tr>
            </tfoot>
          )}
        </table>
      </div>
    </section>
  );
}
