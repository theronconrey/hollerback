# Decision: the owner's turns in an all-trusted group get the owner's mode (G8.5)

## Decision

In a group whose current members are only the owner (`access.owner`) and
contacts in their own right (a pairing approval, or the account holding an
`access.allowed_users` number; `dm_policy: open` makes nobody one, see
"Revised" below),
the owner's turns run the session in `agent.owner_permission_mode` for that
turn and switch back to `agent.permission_mode` afterwards. Groups with a
guest or stranger member, and every other conversation, keep the prompting
mode. Membership is looked up from Signal per turn and the check fails closed
(unknown membership, lookup error, untrusted member -> prompting mode).

## Trade-off considered

Prompt injection: in a group, other members' messages are in the session's
context, so an owner-mode turn (which may run tools without asking) could be
steered by a group member's text. The mitigation is the membership rule: only
people trusted on their own are present, so the residual risk is a trusted
contact deliberately steering the owner's turn — the same trust the owner
already extends to those contacts in their DMs. Guests and strangers never
qualify, because their trust is group-scoped and conditional on the owner
being present and approving, not a standing delegation. The per-turn switch
(and restore even on failure) keeps the exposure to the owner's own turns
instead of the whole group session.

## Alternatives rejected

- Owner mode for the whole group session: would let any member's message run
  tools unasked during anyone's turn — broader exposure, rejected.
- No owner mode in groups at all: the owner is the one person whose tool use
  should not be second-guessed; rejected as the feature's purpose.

## Revised 2026-12-30

Two things in the first cut did not hold the decision above.

- It asked `TrustPolicy.is_trusted(aci, None)` about each member. Under
  `dm_policy: open` that is true for everyone, so every group counted as
  all-trusted, strangers and guests included; under `allowlist` it was true
  for nobody. The check is now `TrustPolicy.is_contact`: a pairing approval,
  or the account last seen holding a listed number. Being let in by an open
  policy is not a standing delegation.
- The session was set back to the group's mode only if the mode the agent
  reported when the session was created differed from it. claude-agent-acp
  creates sessions in `default`, the group's own mode, so the session stayed
  in the owner's mode for whoever spoke next. The mode is now always set
  back, and a session whose reset isn't confirmed is not used again.

## Revised 2026-12-31: opt-in since 0.6.0

A security review before 0.6.0 found that the feature turned itself on for
everyone with `agent.owner_permission_mode` on a mode that doesn't ask, and
that nothing turned it off. It now needs `agent.owner_mode_in_groups: true`
(default false), with a warning at start when the mode doesn't ask. An upgrade
from 0.5.9 changes nothing.

The review also found ways around the membership rule. With the setting on:

- The rule looked at who is in the group, not at who wrote what is in the
  session. A guest could post an instruction and leave, and the owner's next
  turn ran unasked with that text in context. The accounts whose turns a
  group's session has taken are now recorded beside the session, and each must
  qualify now, by the same test as a member. Where that isn't known (a session
  from before 0.6.0, a damaged record) the owner's turn asks. Refusing was
  chosen over starting a fresh session because it loses nothing: the turn
  runs, with its history, and asks.
- A turn with a trust profile ran unasked, against the promise that a
  profile's tools always ask. Such a turn never gets the owner's mode.
- A member signal-cli lists without an account ID was left out, so the group
  looked all-trusted. Its membership now counts as unknown for this check.
  Guests' membership checks are unchanged: such a member is simply not found.
- Someone who joined was noticed up to 15 seconds late. The members are now
  looked up at each such turn, without the cache.
- Setting the mode back could wait for ever. It has 10 seconds; then the
  session is dropped and the reply is still sent.

Not covered, and in the guide as a warning: a trusted contact's own text, web
pages the agent fetched, and files in the group's directory.
