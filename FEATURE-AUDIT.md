# DarkMail — Feature Audit vs. Standard Email Clients
_Baseline: Apple Mail / Spark / Gmail. ✓ have · ◐ partial · ✗ missing_

## Reading
- ✓ View Inbox + folders (Inbox/Sent/Drafts/Junk/Archive/Trash/custom)
- ✓ HTML email rendering (sandboxed) + plain-text fallback
- ✓ Mark read/unread, unread counts per folder
- ✓ AI triage summary + buckets (a DarkMail advantage)
- ◐ Search — works per folder; no global/all-mailboxes search
- ✗ **Attachments: open/download** — names show, but can't be opened/saved
- ✗ **Threading / conversation view** — flat list only
- ✗ **Flag / star** messages
- ✗ Print / export message

## Composing
- ✓ New message, Reply, Forward
- ✓ Signature, Save draft, AI draft
- ✗ **Reply All**
- ✗ **CC / BCC**
- ✗ **Attach files to outgoing mail**
- ✗ Rich-text compose (plain text only)
- ◐ Drafts — saved to Drafts folder, but no "resume/edit draft" flow
- ✗ Recipient autocomplete (from contacts / seen senders)

## Organizing
- ✓ Folders + custom folders; Move / Archive / Junk / Delete (server-reflected)
- ✗ **Empty Trash / Empty Junk**
- ✗ **Multi-select + bulk actions** (select many → archive/delete/move)
- ✗ Flag/star; ◐ Labels (backend exists, no UI)
- ✗ User-defined rules/filters (AI triage covers some of this)

## Accounts & Sync
- ✓ Multiple accounts, IMAP/SMTP, add/remove, dedupe
- ✓ Background sync (interval configurable), Sent recording
- ✓ Native notifications (+ sound toggle)
- ◐ Per-account signature/settings (global only right now)

## Native / UX
- ✓ Native window, menu bar agent, native menus + shortcuts
- ✓ Keyboard nav (↑/↓, Delete, e=archive), Settings window
- ✗ Multiple/compose windows (compose is a modal, not its own window)
- ✗ Swipe/hover quick actions on list rows

## Advanced (defer — after "standing tall")
- Snooze, Send Later, Undo Send, Read receipts
- Unified inbox, VIPs, Smart mailboxes beyond triage
- Rules/filters UI, Templates, Pinning, Block sender

---
## Recommended build order

### Tier 1 — table stakes (do first)
1. **Attachments** — open/download received; attach files to sent
2. **Reply All + CC/BCC** in compose
3. **Flag / star** messages (+ a "Flagged" smart view)
4. **Empty Trash/Junk** + **multi-select bulk actions**

### Tier 2 — strongly expected
5. **Threading / conversation view**
6. **Recipient autocomplete** (directory + seen senders)
7. **Global search** across all mailboxes
8. **Rich-text compose** (bold/italic/links) + **resume drafts**

### Tier 3 — polish / advanced
Snooze · Send Later · Undo Send · rules/filters UI · labels UI · swipe actions · separate compose windows · print
