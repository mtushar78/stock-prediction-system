import { AlertTriangle } from 'lucide-react';
import { Alert } from '../types';

interface AlertsSectionProps {
  alerts: Alert[];
}

/** Holdings whose sell plan needs action now (stop, target, hold date, own date). */
export default function AlertsSection({ alerts }: AlertsSectionProps) {
  if (alerts.length === 0) return null;
  const urgent = alerts.some((a) => a.urgency === 'CRITICAL' || a.urgency === 'HIGH');

  return (
    <section className={`mb-8 rounded-lg p-4 border ${urgent ? 'bg-red-900/20 border-red-600' : 'bg-amber-900/20 border-amber-600'}`}>
      <h2 className={`font-bold flex items-center gap-2 mb-3 text-xl ${urgent ? 'text-red-400' : 'text-amber-300'}`}>
        <AlertTriangle className="w-6 h-6" /> SELL PLAN — {urgent ? 'ACTION NEEDED' : 'HEADS UP'}
      </h2>
      {alerts.map((alert, idx) => {
        const hot = alert.urgency === 'CRITICAL' || alert.urgency === 'HIGH';
        return (
          <div key={idx} className={`flex flex-col md:flex-row justify-between items-start md:items-center p-4 rounded mb-2 gap-3 ${hot ? 'bg-red-950/50' : 'bg-amber-950/40'}`}>
            <div className="flex-1">
              <span className="font-bold text-2xl block mb-1">{alert.ticker}</span>
              <span className={`text-sm block ${hot ? 'text-red-300' : 'text-amber-200'}`}>{alert.reason}</span>
              <span className="text-gray-400 text-xs">Buy: {alert.buy_price} | Current: {alert.current_price}</span>
            </div>
            <div className="flex flex-col items-end gap-2">
              <span className={`text-xl font-bold ${alert.profit_amount >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                {alert.value} ({alert.profit_amount >= 0 ? '+' : ''}{alert.profit_amount.toFixed(0)} BDT)
              </span>
              <span className={`text-white px-4 py-2 rounded font-bold ${hot ? 'bg-red-600' : 'bg-amber-600'}`}>
                {alert.action}
              </span>
            </div>
          </div>
        );
      })}
    </section>
  );
}
