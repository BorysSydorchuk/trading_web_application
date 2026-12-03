import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { AccountPctLine } from './AccountPctLine'

describe('digest «P&L рахунків»: the sum of the trades\' % (owner 2026-12-03)', () => {
  it('shows «Сума % угод», never an average or the summed sizes', () => {
    render(<AccountPctLine block={{ accounts: 2, sum_pct: '3.0200' }} />)
    expect(screen.getByTestId('digest-account-pct')).toHaveTextContent(uk.digests.accountPct.sum)
    expect(screen.getByTestId('digest-pct-sum')).toHaveTextContent('3.02')
    expect(screen.getByTestId('digest-account-pct')).not.toHaveTextContent('середнє')
    expect(screen.getByTestId('digest-account-pct')).not.toHaveTextContent('суми рахунків')
  })

  it('one account or an older snapshot: nothing new', () => {
    const { container } = render(<AccountPctLine block={{ accounts: 1, sum_pct: '1.5000' }} />)
    expect(container).toBeEmptyDOMElement()
    render(<AccountPctLine block={undefined} />)
    expect(screen.queryByTestId('digest-account-pct')).not.toBeInTheDocument()
  })

  it('no usable size, or a snapshot made before the sum: an empty dash', () => {
    render(<AccountPctLine block={{ accounts: 2, sum_pct: null }} />)
    expect(screen.getByTestId('digest-pct-sum')).toHaveTextContent(uk.common.empty)
  })
})
