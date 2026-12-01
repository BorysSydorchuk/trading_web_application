import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { EquityChart } from './EquityChart'
import { HourHeatmap } from './HourHeatmap'
import { RDistributionChart } from './RDistributionChart'

const c = uk.digests.charts
const [, , , , , SATURDAY = '', SUNDAY = ''] = uk.trades.weekdays

describe('digest SVG charts', () => {
  // The API curve starts with its own 0 point at the period start (docs/api.md "Charts data").
  it('draws the API curve as given (origin included) and counts trades without the origin', () => {
    const points = [
      { time: '2026-11-08T23:00:00Z', cum_pnl: '0', cum_pct: '0.0000' },
      { time: '2026-11-10T10:00:00Z', cum_pnl: '100.00', cum_pct: '1.0000' },
      { time: '2026-11-10T12:00:00Z', cum_pnl: '-50.00', cum_pct: '-0.5000' },
    ]
    render(<EquityChart title="Крива" points={points} />)
    expect(screen.getByRole('img', { name: c.equitySummary('Крива', '−0.50%', 2) })).toBeInTheDocument()
    expect(screen.getByTestId('equity-line').getAttribute('points')?.split(' ')).toHaveLength(3)
    expect(screen.getByText(c.equityEnd('−0.50%'))).toBeInTheDocument()
  })

  it('shows the empty state for a curve that is only the origin', () => {
    render(<EquityChart title="Крива" points={[{ time: '2026-11-08T23:00:00Z', cum_pnl: '0', cum_pct: '0' }]} />)
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
  })

  it('never falls back to money: an older digest asks for «Оновити», no size says so', () => {
    const at = '2026-11-10T10:00:00Z'
    const { unmount } = render(<EquityChart title="Крива" points={[{ time: at, cum_pnl: '0' }, { time: at, cum_pnl: '9' }]} />)
    expect(screen.getByText(c.equityOutdated)).toBeInTheDocument()
    unmount()
    const unsized = [{ time: at, cum_pnl: '0', cum_pct: null }, { time: at, cum_pnl: '9', cum_pct: null }]
    render(<EquityChart title="Крива" points={unsized} />)
    expect(screen.getByText(c.equityNoSize)).toBeInTheDocument()
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
  })

  it('folds 0.5 R buckets into six bins; exactly −1 R moves to «≤ −1R»; empty bins have no bar', () => {
    const { container } = render(
      <RDistributionChart
        buckets={[
          { lower: '-3.0000', upper: '-2.5000', count: 1 },
          { lower: '-1.5000', upper: '-1.0000', count: 2 },
          { lower: '-1.0000', upper: '-0.5000', count: 5 },
          { lower: '0.0000', upper: '0.5000', count: 1 },
          { lower: '0.5000', upper: '1.0000', count: 4 },
          { lower: '3.0000', upper: '3.5000', count: 2 },
        ]}
        exactlyMinusOne={2}
      />,
    )
    const summary = c.rSummary('≤ −1R: 5; −1…0: 3; 0…1: 5; 1…2: 0; 2…3: 0; ≥ 3R: 2')
    expect(screen.getByRole('img', { name: summary })).toBeInTheDocument()
    expect(container.querySelectorAll('[data-bin]')).toHaveLength(6)
    expect(container.querySelectorAll('[data-bar]')).toHaveLength(4)
    expect(container.querySelector('[data-bin="1-2"] [data-bar]')).toBeNull()
  })

  it('keeps «< −1R» for a digest saved before the exact −1 R count existed', () => {
    render(<RDistributionChart buckets={[{ lower: '-1.0000', upper: '-0.5000', count: 2 }]} />)
    const summary = c.rSummary('< −1R: 0; −1…0: 2; 0…1: 0; 1…2: 0; 2…3: 0; ≥ 3R: 0')
    expect(screen.getByRole('img', { name: summary })).toBeInTheDocument()
  })

  it('draws heatmap cells with a weekend row only when present', () => {
    const { container } = render(
      <HourHeatmap cells={[{ weekday: 0, hour: 9, trades: 2, total_r: '1.0000' }, { weekday: 5, hour: 11, trades: 1, total_r: '-0.5000' }]} />,
    )
    expect(container.querySelectorAll('[data-cell]')).toHaveLength(2)
    const best = c.cell(uk.trades.weekdays[0] ?? '', '09', 2, '+1.00R')
    const worst = c.cell(SATURDAY, '11', 1, '−0.50R')
    expect(screen.getByRole('img', { name: c.heatmapSummary(best, worst) })).toBeInTheDocument()
    expect(screen.getByText(SATURDAY)).toBeInTheDocument()
    expect(screen.queryByText(SUNDAY)).not.toBeInTheDocument()
    expect(container.querySelector('[data-cell="0-9"] rect')).toHaveClass('fill-profit-mid')
    expect(container.querySelector('[data-cell="5-11"] rect')).toHaveClass('fill-loss-mid')
  })

  it('a heatmap cell without R is neutral; an older digest asks for «Оновити», never money', () => {
    const { container, unmount } = render(<HourHeatmap cells={[{ weekday: 0, hour: 9, trades: 1, total_r: null }]} />)
    expect(container.querySelector('[data-cell="0-9"] rect')).toHaveClass('fill-faint')
    unmount()
    render(<HourHeatmap cells={[{ weekday: 0, hour: 9, trades: 1 }]} />)
    expect(screen.getByText(c.heatmapOutdated)).toBeInTheDocument()
  })

  it('shows an empty note without data', () => {
    render(<RDistributionChart buckets={[]} />)
    expect(screen.getByText(c.empty)).toBeInTheDocument()
  })
})
