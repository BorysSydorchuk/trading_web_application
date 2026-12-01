import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { AccountPctLine } from './AccountPctLine'

describe('digest «P&L рахунків»: only the average of the accounts (owner 2026-12-01)', () => {
  it('shows «середнє по рахунках» and nothing of the summed sizes', () => {
    render(<AccountPctLine block={{ accounts: 2, equal_weighted: '1.5000' }} />)
    expect(screen.getByTestId('digest-account-pct')).toHaveTextContent(uk.digests.accountPct.equalWeighted)
    expect(screen.getByTestId('digest-pct-equal')).toHaveTextContent('1.5')
    expect(screen.getByTestId('digest-account-pct')).not.toHaveTextContent('суми рахунків')
  })

  it('one account or an older snapshot: nothing new', () => {
    const { container } = render(<AccountPctLine block={{ accounts: 1, equal_weighted: '1.5000' }} />)
    expect(container).toBeEmptyDOMElement()
    render(<AccountPctLine block={undefined} />)
    expect(screen.queryByTestId('digest-account-pct')).not.toBeInTheDocument()
  })

  it('no usable size: an empty dash', () => {
    render(<AccountPctLine block={{ accounts: 2, equal_weighted: null }} />)
    expect(screen.getByTestId('digest-pct-equal')).toHaveTextContent(uk.common.empty)
  })
})
