# Admit customers with invitations

Set `PROVISIOND_ENROLMENT=invitation` and configure the operator listener with an administrator.
Set `PROVISIOND_ENROLMENT=open` to accept public enrolment. Mainnet requires an explicit choice.
An assignable account with `internal_pilot.operator_only: true` requires invitation enrolment.

Use the operator listener with an administrator's normal bearer credential.

| Request | Result |
| --- | --- |
| `POST /v1/invitations` with `{}` | `200` with `id` and `invitation_code`. Give the code privately to the intended customer |
| `GET /v1/invitations` | `200` with `invitations` and `next_after`. Each row contains `id`, `created_at`, `used_at` and `withdrawn_at`. Use `?after=<next_after>` for the next page |
| `POST /v1/invitations/{id}/actions/withdraw` with `{}` | `200` with `id` and `withdrawn_at`. A repeated withdrawal returns the same timestamp |

The service stores a hash of the 256-bit code. If creation's response is lost, withdraw the
unused entry by ID and create another. Listing never returns the code or its hash.

An invitation accepts repeated enrolments while it is unused and open. The first activation
consumes it. If a customer loses the enrolment reply, they can obtain a fresh admission token and
enrol again with the same invitation. Fund the signup whose two credentials were saved. A
withdrawal blocks future enrolments. Earlier pending signups may still pay and activate, including
multiple signups made with the same invitation. Their normal expiry and recovery rules apply.
Withdraw a misplaced code promptly. An invitation has at most three pending signups at a time, and refuses
more with `invitation_not_valid` until one of them has expired and been removed, which waits for its deposits
to be final. So it gives at most three accounts
([D-212](decisions.md#d-212-one-caller-cannot-use-up-the-places-of-the-others)).
