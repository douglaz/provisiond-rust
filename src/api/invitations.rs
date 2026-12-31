//! API-32 to API-35 and WIR-12: an invitation is spent at activation, in the credit transaction.
use super::*;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Mode {
    Open,
    Invitation,
}

impl Mode {
    pub(super) fn load(real_money: bool) -> Result<Self> {
        const SETTING: &str = "PROVISIOND_ENROLMENT";
        if std::env::var_os(SETTING).is_none() && !real_money {
            return Ok(Self::Open);
        }
        match crate::environment::var(SETTING).as_deref() {
            Ok("open") => Ok(Self::Open),
            Ok("invitation") => Ok(Self::Invitation),
            _ => anyhow::bail!("{SETTING} must be open or invitation"),
        }
    }
}

/// D-212: a customer whose reply was lost enrols again. More pending signups than these would let one
/// invitation use up the places of the others (API-41).
const PENDING: i64 = 3;

fn refused(reason: &str, message: &str) -> Error {
    Error::new("invalid_request", message, false, json!({"reason":reason}))
}

pub(super) fn digest(mode: Mode, body: &Value) -> Result<Option<String>> {
    if mode == Mode::Open {
        return Ok(None);
    }
    let code = body
        .get("invitation_code")
        .ok_or_else(|| refused("invitation_required", "An invitation is required to enrol"))?;
    let code = code
        .as_str()
        .filter(|s| auth::exact_secret(s, "pvd_i_"))
        .ok_or_else(invalid)?;
    Ok(Some(wire::digest(code.as_bytes())))
}

fn invalid() -> Error {
    refused("invitation_not_valid", "This invitation cannot be used")
}

pub(super) async fn admit(tx: &mut Transaction, digest: &Option<String>) -> Result<Option<String>> {
    let Some(digest) = digest else {
        return Ok(None);
    };
    let rows = tx
        .rows(
            "SELECT id::text FROM provisiond.invitations WHERE code_digest=$1
         AND used_at IS NULL AND withdrawn_at IS NULL FOR UPDATE",
            &[&digest],
        )
        .await?;
    let id: String = rows.first().ok_or_else(invalid)?.get(0);
    let pending: i64 = tx
        .rows(
            "SELECT count(*) FROM provisiond.enrolments e JOIN provisiond.tenants t ON t.id=e.tenant_id
             WHERE e.invitation_id=$1::text::uuid AND t.status='pending'",
            &[&id],
        )
        .await?[0]
        .get(0);
    if pending >= PENDING {
        return Err(refused(
            "invitation_not_valid",
            "This invitation has too many signups that nobody paid for",
        )
        .into());
    }
    Ok(Some(id))
}

pub(super) async fn activate(tx: &mut Transaction, tenant: &str) -> Result<()> {
    tx.rows("UPDATE provisiond.invitations SET used_at=transaction_timestamp()
             WHERE used_at IS NULL AND id=(SELECT invitation_id FROM provisiond.enrolments WHERE tenant_id=$1)
             RETURNING id", &[&tenant]).await?;
    Ok(())
}

impl State {
    pub(super) async fn invitation_action(
        &self,
        r: &Request,
        act: Act,
        id: &str,
        audit: &mut Option<Value>,
    ) -> Result<(u16, Value)> {
        if act == Act::InvitationList {
            let cursor = r
                .target
                .split_once('?')
                .map(|(_, q)| {
                    let after = q
                        .strip_prefix("after=")
                        .ok_or_else(|| Error::field("/after"))?;
                    uuid::Uuid::parse_str(after)
                        .map(|u| u.to_string())
                        .map_err(|_| Error::field("/after"))
                })
                .transpose()?;
            let mut entries = self.store.value(
                "SELECT COALESCE(jsonb_agg(jsonb_build_object('id',id,'created_at',provisiond.wire_time(created_at),
                    'used_at',provisiond.wire_time(used_at),'withdrawn_at',provisiond.wire_time(withdrawn_at))
                    ORDER BY id),'[]'::jsonb)::text FROM
                   (SELECT * FROM provisiond.invitations WHERE ($1::text IS NULL OR id>$1::text::uuid)
                    ORDER BY id LIMIT 101) page", &[&cursor],
            ).await?;
            let entries = entries.as_array_mut().context("invitation list")?;
            let next = if entries.len() > 100 {
                entries.pop();
                entries.last().context("invitation page")?["id"].clone()
            } else {
                Value::Null
            };
            return Ok((200, json!({"invitations":entries,"next_after":next})));
        }
        let mut event = audit.take().context("invitation audit record")?;
        let mut outcome = "refused";
        let result = self
            .invitation_write(r, act, id, &mut event, &mut outcome)
            .await;
        self.decided(event, outcome, &result);
        result
    }

    async fn invitation_write(
        &self,
        r: &Request,
        act: Act,
        id: &str,
        event: &mut Value,
        outcome: &mut &'static str,
    ) -> Result<(u16, Value)> {
        wire::least(wire::unknown(&wire::parse(&r.body)?, &[]))?;
        let component = self.store.component();
        let mut tx = component.begin().await?;
        let body = if act == Act::InvitationCreate {
            let id = uuid::Uuid::new_v4().to_string();
            let code = auth::secret("pvd_i_")?;
            tx.rows("INSERT INTO provisiond.invitations(id,code_digest) VALUES($1::text::uuid,$2) RETURNING id",
                &[&id,&wire::digest(code.as_bytes())]).await?;
            json!({"id":id,"invitation_code":code})
        } else {
            let id = uuid::Uuid::parse_str(id)
                .map_err(|_| Error::missing())?
                .to_string();
            let rows = tx.rows("UPDATE provisiond.invitations SET withdrawn_at=COALESCE(withdrawn_at,transaction_timestamp())
               WHERE id=$1::text::uuid RETURNING provisiond.wire_time(withdrawn_at)", &[&id]).await?;
            let at: String = rows.first().ok_or_else(Error::missing)?.get(0);
            json!({"id":id,"withdrawn_at":at})
        };
        event["target"] = body["id"].clone();
        let commit = self.commit_recorded(&component, tx, event.clone()).await?;
        *outcome = "uncertain";
        ensure!(
            commit.wait().await? == CommitOutcome::Acknowledged,
            "invitation write unacknowledged"
        );
        *outcome = "acknowledged";
        Ok((200, body))
    }
}
