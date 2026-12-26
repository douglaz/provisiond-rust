use super::*;
use bech32::{ByteIterExt, Fe32IterExt, Hrp};
use lightning_invoice::{Bolt11Invoice, Currency};

const DONATION: &str = "lnbc1pvjluezsp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygspp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twvus8g6rfwvs8qun0dfjkxaq9qrsgq357wnc5r2ueh7ck6q93dj32dlqnls087fxdwk8qakdyafkq3yap9us6v52vjjsrvywa6rt52cm9r9zqt8r2t7mlcwspyetp5h2tztugp9lfyql";
const COFFEE: &str = "lnbc2500u1pvjluezsp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygspp5qqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdq5xysxxatsyp3k7enxv4jsxqzpu9qrsgquk0rl77nj30yxdy8j9vdx85fkpmdla2087ne0xh8nhedh8w27kyke0lp53ut353s06fv3qfegext0eh0ymjpf39tuven09sam30g4vgpfna3rh";
const TRIAL: &str = "lnbcrt100u1p43a5qupp5kmyryry7auq72sns77gmpmnx34yv5tyzajqcndrelwk69493ckqqdpl2d6kyumrwf5hqarfdahzqur4wf3ksctnv5azq4jdxys8xatzwd3hy6tsw35k7mscqzzsxqzjcsp5e5qm6zkyekw05qn8a42dswzd4nta6c497m0jhmn5f5zh996qlyfs9qxpqysgqcdvykfhn42h0d7f7a5kp3xxqrm0pkz9stm9ucas7ehqxyvzxx388xw8s3a6wg9w0r0ehevv225sj43g3jw9eep3f47x07mqec5k9wyspjnufyp";
pub(in crate::engine) const TRIAL_HASH: &str =
    "b6c8320c9eef01e54270f791b0ee668d48ca2c82ec8189b479fbada2d4b1c580";

#[test]
fn prv51_decodes_bolt11_vectors_and_the_regtest_trial() {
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
        assert_eq!(invoice.fields.network, network);
        assert_eq!(invoice.fields.currency, "BTC");
        assert_eq!(invoice.fields.payment_hash, payment_hash);
        assert_eq!(invoice.fields.amount_msat, amount);
        assert_eq!(invoice.fields.timestamp.timestamp(), timestamp);
        assert_eq!(invoice.fields.expires_at.timestamp(), timestamp + expiry);
    }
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

pub(in crate::engine) fn at(prefix: &str, timestamp: i64) -> String {
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(TRIAL).unwrap();
    let timestamp = (0..7)
        .rev()
        .map(|index| Fe32::try_from((timestamp >> (5 * index)) & 31).unwrap());
    let fields: Vec<_> = trial.fe32_iter::<std::iter::Empty<u8>>().collect();
    let words: Vec<_> = timestamp
        .chain(fields[7..fields.len() - 104].iter().copied())
        .collect();
    signed(prefix, &words)
}

fn signed(prefix: &str, words: &[Fe32]) -> String {
    use k256::ecdsa::SigningKey;

    let key = SigningKey::from_slice(&[1; 32]).unwrap();
    let (signature, recovery) = key
        .sign_prehash_recoverable(&signature_digest(prefix, words))
        .unwrap();
    let hrp = Hrp::parse(prefix).unwrap();
    words
        .iter()
        .copied()
        .chain(
            signature
                .to_bytes()
                .into_iter()
                .chain([recovery.to_byte()])
                .bytes_to_fes(),
        )
        .with_checksum::<Bolt11Checksum>(&hrp)
        .chars()
        .collect()
}

#[test]
fn prv51_refuses_invalid_recovery_id_with_valid_checksum() {
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(TRIAL).unwrap();
    let mut words: Vec<_> = trial.fe32_iter::<std::iter::Empty<u8>>().collect();
    *words.last_mut().unwrap() = Fe32::try_from(4u8).unwrap();
    let encoded: String = words
        .into_iter()
        .with_checksum::<Bolt11Checksum>(&trial.hrp())
        .chars()
        .collect();
    assert!(decode(&encoded).is_none());
}

fn trial_words(timestamp: i64) -> Vec<Fe32> {
    let encoded = at("lnbcrt100u", timestamp);
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(&encoded).unwrap();
    let mut words: Vec<_> = trial.fe32_iter::<std::iter::Empty<u8>>().collect();
    words.truncate(words.len() - 104);
    words
}

fn tagged(words: &mut Vec<Fe32>, tag: char, values: &[Fe32]) {
    words.extend([
        Fe32::from_char(tag).unwrap(),
        Fe32::try_from((values.len() / 32) as u8).unwrap(),
        Fe32::try_from((values.len() % 32) as u8).unwrap(),
    ]);
    words.extend(values);
}

fn assert_reference(invoice: &str) {
    let native = decode(invoice).unwrap_or_else(|| {
        let (hrp, _) = invoice.rsplit_once('1').unwrap();
        panic!("native decoder refused fixture with HRP {hrp}");
    });
    let reference = invoice.parse::<Bolt11Invoice>().unwrap();
    let network = match reference.currency() {
        Currency::Bitcoin => "bitcoin",
        Currency::BitcoinTestnet => "testnet",
        Currency::Regtest => "regtest",
        Currency::Simnet => "simnet",
        Currency::Signet => "signet",
    };
    assert_eq!(native.fields.network, network);
    assert_eq!(native.fields.amount_msat, reference.amount_milli_satoshis());
    assert_eq!(
        native.fields.payment_hash,
        reference.payment_hash().to_string()
    );
    assert_eq!(
        native.fields.timestamp.timestamp() as u64,
        reference.duration_since_epoch().as_secs()
    );
    assert_eq!(
        native.fields.expires_at.timestamp() as u64,
        reference.expires_at().unwrap().as_secs()
    );
    assert_eq!(
        native.payee_pubkey,
        reference.get_payee_pub_key().to_string()
    );
}

#[test]
fn prv51_bolt11_matches_reference_on_signed_invoices() {
    for invoice in [DONATION, COFFEE, TRIAL] {
        assert_reference(invoice);
    }
    for prefix in ["lnbc", "lntb", "lnbcrt", "lnsb", "lntbs"] {
        for amount in ["", "1", "1m", "1u", "1n", "10p", "10000010p", "18446744"] {
            assert_reference(&at(&format!("{prefix}{amount}"), 1_800_000_000));
        }
    }
    let mut words = trial_words(2_000_000_000);
    // An unknown tagged field is covered by the signature even though it is skipped.
    tagged(&mut words, 'z', &[Fe32::Q]);
    assert_reference(&signed("lnbcrt100u", &words));

    let point = k256::ecdsa::SigningKey::from_slice(&[1; 32]).unwrap();
    let payee: Vec<_> = point
        .verifying_key()
        .to_encoded_point(true)
        .as_bytes()
        .iter()
        .copied()
        .bytes_to_fes()
        .collect();
    tagged(&mut words, 'n', &payee);
    assert_reference(&signed("lnbcrt100u", &words));

    // Syntax readers agree on the declared instant even for a lifetime the payer gate refuses.
    let donation = CheckedHrpstring::new::<Bolt11Checksum>(DONATION).unwrap();
    let mut long_lived: Vec<_> = donation.fe32_iter::<std::iter::Empty<u8>>().collect();
    long_lived.truncate(long_lived.len() - 104);
    let expiry: Vec<_> = (0..4)
        .rev()
        .map(|i| Fe32::try_from((86_401 >> (i * 5)) & 31).unwrap())
        .collect();
    tagged(&mut long_lived, 'x', &expiry);
    assert_reference(&signed("lnbc", &long_lived));
}

#[test]
fn prv51_bolt11_refuses_malformed_or_ambiguous_fields() {
    for amount in [
        "1a",
        "11p",
        "18446745",
        "18446744073709551616p",
        "18446744073709551615",
    ] {
        let invoice = at(&format!("lnbcrt{amount}"), 1_800_000_000);
        assert!(decode(&invoice).is_none(), "{amount}");
        assert!(invoice.parse::<Bolt11Invoice>().is_err(), "{amount}");
    }
    let fields = trial_words(1_800_000_000);
    let hash = [Fe32::Q; 52];
    let description = b"duplicate"
        .iter()
        .copied()
        .bytes_to_fes()
        .collect::<Vec<_>>();
    let other_key = k256::ecdsa::SigningKey::from_slice(&[2; 32]).unwrap();
    let other_payee: Vec<_> = other_key
        .verifying_key()
        .to_encoded_point(true)
        .as_bytes()
        .iter()
        .copied()
        .bytes_to_fes()
        .collect();
    for (tag, words) in [
        ('p', &hash[..]),
        ('s', &hash),
        ('d', &description),
        ('h', &hash),
        ('x', &[Fe32::Q]),
        ('n', &other_payee[..52]),
        ('n', &other_payee),
    ] {
        let mut invalid = fields.clone();
        tagged(&mut invalid, tag, words);
        // The handoff refuses ambiguous or malformed tags even if a reader skips one.
        assert!(decode(&signed("lnbcrt100u", &invalid)).is_none(), "{tag}");
    }
    let mut truncated_field = fields.clone();
    truncated_field.extend([Fe32::Q, Fe32::Q, Fe32::Q]);
    truncated_field.pop();
    let hrp = Hrp::parse("lnbcrt100u").unwrap();
    let zero_signature: String = fields
        .iter()
        .copied()
        .chain([Fe32::Q; 104])
        .with_checksum::<Bolt11Checksum>(&hrp)
        .chars()
        .collect();
    for invalid in [
        zero_signature,
        signed("lnbcrt100u", &truncated_field),
        format!("L{}", &TRIAL[1..]),
        TRIAL[..TRIAL.len() - 6].to_owned(),
        format!("{}q", &TRIAL[..TRIAL.len() - 1]),
    ] {
        assert!(decode(&invalid).is_none());
        assert!(invalid.parse::<Bolt11Invoice>().is_err());
    }
}

#[test]
fn prv51_bolt11_refuses_a_noncanonical_signature_like_the_reference() {
    let trial = CheckedHrpstring::new::<Bolt11Checksum>(TRIAL).unwrap();
    let mut words: Vec<_> = trial.fe32_iter::<std::iter::Empty<u8>>().collect();
    let signature: Vec<_> = words
        .split_off(words.len() - 104)
        .into_iter()
        .fes_to_bytes()
        .collect();
    let compact = Signature::from_slice(&signature[..64]).unwrap();
    let high_s =
        Signature::from_scalars(compact.r().to_bytes(), (-*compact.s()).to_bytes()).unwrap();
    assert!(high_s.normalize_s().is_some());
    let variant: String = words
        .into_iter()
        .chain(
            high_s
                .to_bytes()
                .into_iter()
                .chain([signature[64] ^ 1])
                .bytes_to_fes(),
        )
        .with_checksum::<Bolt11Checksum>(&trial.hrp())
        .chars()
        .collect();
    assert!(variant.parse::<Bolt11Invoice>().is_err());
    assert!(
        decode(&variant).is_none(),
        "a high-S signature must be refused"
    );
}
