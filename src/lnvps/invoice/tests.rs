use super::*;
use bech32::{Fe32IterExt, Hrp};

const DONATION: &str = "lnbc1pvjluezsp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygspp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twvus8g6rfwvs8qun0dfjkxaq9qrsgq357wnc5r2ueh7ck6q93dj32dlqnls087fxdwk8qakdyafkq3yap9us6v52vjjsrvywa6rt52cm9r9zqt8r2t7mlcwspyetp5h2tztugp9lfyql";
const COFFEE: &str = "lnbc2500u1pvjluezsp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygspp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdq5xysxxatsyp3k7enxv4jsxqzpu9qrsgquk0rl77nj30yxdy8j9vdx85fkpmdla2087ne0xh8nhedh8w27kyke0lp53ut353s06fv3qfegext0eh0ymjpf39tuven09sam30g4vgpfna3rh";
const TRIAL: &str = "lnbcrt100u1p43a5qupp5kmyryry7auq72sns77gmpmnx34yv5tyzajqcndrelwk69493ckqqdpl2d6kyumrwf5hqarfdahzqur4wf3ksctnv5azq4jdxys8xatzwd3hy6tsw35k7mscqzzsxqzjcsp5e5qm6zkyekw05qn8a42dswzd4nta6c497m0jhmn5f5zh996qlyfs9qxpqysgqcdvykfhn42h0d7f7a5kp3xxqrm0pkz9stm9ucas7ehqxyvzxx388xw8s3a6wg9w0r0ehevv225sj43g3jw9eep3f47x07mqec5k9wyspjnufyp";
pub(crate) const TRIAL_HASH: &str =
    "b6c8320c9eef01e54270f791b0ee668d48ca2c82ec8189b479fbada2d4b1c580";

#[test]
fn prv51_decodes_bolt11_vectors_and_the_expired_regtest_trial() {
    let hash = "0001020304050607080900010203040506070809000102030405060708090102";
    for (encoded, network, payment_hash, amount, timestamp, expiry) in [
        (DONATION, "bitcoin", hash, None, 1496314658, 3600),
        (
            &COFFEE.to_ascii_uppercase(),
            "bitcoin",
            hash,
            Some(250_000_000),
            1496314658,
            60,
        ),
        (
            TRIAL,
            "regtest",
            TRIAL_HASH,
            Some(10_000_000),
            1797181468,
            600,
        ),
    ] {
        let invoice = decode(encoded).unwrap();
        assert_eq!(invoice.network, network);
        assert_eq!(invoice.currency, "BTC");
        assert_eq!(invoice.payment_hash, payment_hash);
        assert_eq!(invoice.amount_msat, amount);
        assert_eq!(invoice.timestamp.timestamp(), timestamp);
        assert_eq!(invoice.expires_at.timestamp(), timestamp + expiry);
    }
    assert!(decode(TRIAL).unwrap().expires_at < Utc::now());
    let corrupt = TRIAL.strip_suffix('p').unwrap().to_owned() + "q";
    assert!(decode(&corrupt).is_none());
}

#[test]
fn prv51_refuses_a_checksummed_invoice_without_a_description() {
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(TRIAL).unwrap();
    let words: Vec<_> = trial.fe32_iter::<std::iter::Empty<u8>>().collect();
    let tag = 7 + 3 + 52; // Timestamp, then the payment hash field.
    assert_eq!(words[tag].to_char(), 'd');
    let end =
        tag + 3 + usize::from(words[tag + 1].to_u8()) * 32 + usize::from(words[tag + 2].to_u8());
    let encoded: String = words[..tag]
        .iter()
        .chain(&words[end..])
        .copied()
        .with_checksum::<Bolt11Checksum>(&trial.hrp())
        .chars()
        .collect();
    assert!(
        decode(&encoded).is_none(),
        "a checksummed invoice still needs a description"
    );
}

// A fixture invoice with verification intentionally limited to its checksum.
pub(crate) fn at(prefix: &str, timestamp: i64) -> String {
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(TRIAL).unwrap();
    let timestamp = (0..7)
        .rev()
        .map(|index| Fe32::try_from((timestamp >> (5 * index)) & 31).unwrap());
    let hrp = Hrp::parse(prefix).unwrap();
    timestamp
        .chain(trial.fe32_iter::<std::iter::Empty<u8>>().skip(7))
        .with_checksum::<Bolt11Checksum>(&hrp)
        .chars()
        .collect()
}
