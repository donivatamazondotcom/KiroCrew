/**
 * A Bot's pause of a Bot it created (kirodotdev/KiroCrew#62383) leaves a notice row
 * naming the pausing Bot. It lands while the paused Bot's turn runs, so a collapsed
 * turn must still show it: it is the one place the person sees which Bot paused it.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import TurnBlock from '../pages/chat/TurnBlock'
import { groupDisplayItems, applyRunningState } from '../pages/chat/groupDisplayItems'
import type { TurnItem } from '../pages/chat/types'
import type { ChatMessage } from '../types'

const renderTurnItem = (it: TurnItem): ReactNode => (
  it.kind === 'single'
    ? <div key={`m${it.msg.ts}`} data-testid={`row-${it.msg.role}`}>{it.msg.content}</div>
    : <div key={`g${it.startIdx}`} data-testid="row-group" />
)

let seq = 0
const tool = (): ChatMessage => ({ role: 'tool', content: '🔧 Running: shell', ts: `${++seq}` })

describe('a collapsed turn', () => {
  it('keeps the notice that another Bot paused this one visible', () => {
    seq = 0
    const messages: ChatMessage[] = [
      { role: 'user', content: 'run the report', ts: `${++seq}` },
      tool(),
      {
        role: 'notice', content: 'Bot cos-bot paused this bot. 0 workers stopped. Resume from its profile.',
        cls: 'msg msg-info', ts: `${++seq}`,
        meta: { kind: 'bot_paused_by_bot_notice', stopped: 0, bot: true, by: 'cos-bot' },
      },
      tool(),
      { role: 'assistant', content: 'The report is half done.', ts: `${++seq}` },
    ]
    const items = applyRunningState(groupDisplayItems(messages), false)
    const turn = items.find(i => i.kind === 'turn')
    const { container } = render(
      <TurnBlock turn={turn as never} renderItem={renderTurnItem} collapseAll disclosureKey="t" />,
    )
    expect(container.querySelectorAll('[data-collapsed="true"]')).toHaveLength(2)
    const row = screen.getByTestId('row-notice')
    expect(row.textContent).toContain('Bot cos-bot paused this bot')
    expect(row.closest('[data-collapsed="true"]')).toBeNull()
  })
})
