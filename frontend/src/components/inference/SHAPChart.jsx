import React, { useState } from 'react';
import {
  BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, ReferenceLine
} from 'recharts';
import { formatFeatureName } from '../../utils/helpers';

const SHAPChart = ({ shapValues = {}, prognosisShapValues = null }) => {
  const hasPrognosisShap = prognosisShapValues && Object.keys(prognosisShapValues).length > 0;
  const [target, setTarget] = useState('diagnosis');

  const activeMap = target === 'prognosis' && hasPrognosisShap ? prognosisShapValues : (shapValues || {});

  const data = Object.entries(activeMap)
    .map(([key, value]) => ({
      feature: formatFeatureName(key),
      value: Number(value),
      abs: Math.abs(Number(value)),
    }))
    .sort((a, b) => b.abs - a.abs)
    .slice(0, 8);

  if (data.length === 0) {
    return (
      <div className="surface-elevated h-full flex flex-col items-center justify-center p-6">
        <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
          No SHAP data available for this case.
        </p>
      </div>
    );
  }

  const CustomTooltip = ({ active, payload }) => {
    if (!active || !payload?.length) return null;
    const d = payload[0].payload;
    const positive = d.value > 0;
    const posLabel = target === 'prognosis' ? 'Increases hazard risk' : 'Raises malignancy probability';
    const negLabel = target === 'prognosis' ? 'Improves survival outlook' : 'Lowers malignancy probability';
    return (
      <div
        className="p-3 rounded-lg text-sm shadow-xl"
        style={{
          background: 'var(--surface-overlay)',
          border: '1px solid var(--surface-border-hi)',
          fontFamily: "'Outfit', sans-serif",
        }}
      >
        <p className="font-medium mb-1" style={{ color: 'var(--text-primary)' }}>{d.feature}</p>
        <p style={{ color: positive ? '#C03040' : '#2B7A57' }}>
          {d.value > 0 ? '+' : ''}{d.value.toFixed(4)}
        </p>
        <p className="text-xs mt-1" style={{ color: 'var(--text-tertiary)' }}>
          {positive ? posLabel : negLabel}
        </p>
      </div>
    );
  };

  return (
    <div className="surface-elevated h-full flex flex-col p-6">
      <div className="flex items-center justify-between gap-2 mb-4 flex-wrap">
        <p className="text-sm font-medium" style={{ color: 'var(--text-secondary)' }}>
          Feature contributions (SHAP)
        </p>

        {hasPrognosisShap && (
          <div
            className="flex p-1 rounded-lg gap-1"
            style={{ background: 'var(--surface-base)', border: '1px solid var(--surface-border)' }}
          >
            {[
              { id: 'diagnosis', label: 'Diagnosis' },
              { id: 'prognosis', label: 'Prognosis' },
            ].map(({ id, label }) => (
              <button
                key={id}
                onClick={() => setTarget(id)}
                className="px-2.5 py-1 rounded-md text-xs font-medium transition-all"
                style={{
                  background: target === id ? 'var(--surface-overlay)' : 'transparent',
                  color: target === id ? 'var(--accent)' : 'var(--text-tertiary)',
                  border: target === id ? '1px solid var(--surface-border-hi)' : '1px solid transparent',
                }}
              >
                {label}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="flex-1 w-full min-h-[280px]">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart
            data={data}
            layout="vertical"
            margin={{ top: 2, right: 16, left: 4, bottom: 2 }}
          >
            <XAxis type="number" hide />
            <YAxis
              dataKey="feature"
              type="category"
              axisLine={false}
              tickLine={false}
              tick={{ fill: 'var(--text-secondary)', fontSize: 11, fontFamily: "'Outfit', sans-serif" }}
              width={94}
            />
            <Tooltip
              cursor={{ fill: 'var(--surface-base)' }}
              content={<CustomTooltip />}
            />
            <ReferenceLine x={0} stroke="var(--surface-border-hi)" />
            <Bar dataKey="value" radius={[0, 4, 4, 0]} barSize={16}>
              {data.map((entry, i) => (
                <Cell key={i} fill={entry.value > 0 ? '#C03040' : '#2B7A57'} />
              ))}
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div
        className="flex items-center justify-center gap-6 mt-4 pt-4 text-xs"
        style={{ borderTop: '1px solid var(--surface-border)', color: 'var(--text-secondary)' }}
      >
        <div className="flex items-center gap-1.5">
          <div className="w-2.5 h-2.5 rounded-sm" style={{ background: '#2B7A57' }} />
          <span>{target === 'prognosis' ? 'Lower hazard risk' : 'Toward benign'}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <div className="w-2.5 h-2.5 rounded-sm" style={{ background: '#C03040' }} />
          <span>{target === 'prognosis' ? 'Higher hazard risk' : 'Toward malignant'}</span>
        </div>
      </div>
    </div>
  );
};

export default SHAPChart;
