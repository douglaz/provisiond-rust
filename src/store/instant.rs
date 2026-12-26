//! Instants as PostgreSQL sends them.
use anyhow::Result;
use chrono::{DateTime, Utc};
use tokio_postgres::types::{
    FromSql, IsNull, ToSql, Type, accepts, private::BytesMut, to_sql_checked,
};

/// A `timestamptz` as PostgreSQL holds and sends it: signed microseconds from 2000-01-01 00:00:00
/// UTC. The finite range runs from 4714 BC to the end of year 294276, which neither RFC 3339 text
/// nor `chrono` covers. SQL's `extract(epoch FROM ...)` rounds away microseconds near its end.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct PgInstant(pub(crate) i64);

impl PgInstant {
    /// 294277-01-01 00:00:00 UTC, the first instant PostgreSQL refuses.
    pub(crate) const END: i64 = 9_223_371_331_200_000_000;
}

impl<'a> FromSql<'a> for PgInstant {
    fn from_sql(_: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        i64::from_sql(&Type::INT8, raw).map(Self)
    }
    accepts!(TIMESTAMPTZ);
}

impl ToSql for PgInstant {
    fn to_sql(
        &self,
        _: &Type,
        out: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>> {
        self.0.to_sql(&Type::INT8, out)
    }
    accepts!(TIMESTAMPTZ);
    to_sql_checked!();
}

pub(crate) fn parse_pg_time(s: &str) -> Result<DateTime<Utc>> {
    let mut s = s.replace(' ', "T");
    if s.ends_with("+00") {
        s.push_str(":00");
    }
    Ok(DateTime::parse_from_rfc3339(&s)?.with_timezone(&Utc))
}
