//! WIR-4, API-28, SEC-3 (D-87, D-88): whether the caller's `X-Correlation-Id` is adopted.
//!
//! WIR-4 lets the server adopt the caller's correlation id or generate one. The id is printed in
//! every line about the request, returned in the reply and stored with an operation (API-28), so a
//! value that could be a credential is never adopted: SEC-3 keeps credentials out of log lines,
//! results and stored metadata. `connection` asks this once, after the whole request (its body
//! included) is read and before anything about the request is printed or stored.
use crate::http::Request;

/// The stem every credential the service issues starts with: spending tokens `pvd_s_`, recovery
/// credentials `pvd_r_` and admission tokens `pvd_a_` (`auth::secret`, `Admission::issue`).
const CREDENTIAL_STEM: &str = "pvd_";

/// The caller's correlation id when it is adopted; `None` when the header is absent, oversized
/// (over 128 bytes), not printable ASCII, or could be a secret. On `None` the caller generates an
/// id exactly as for an absent header. The value is only compared here: nothing prints it.
pub(super) fn adopted(r: &Request, operator: bool) -> Option<&str> {
    let value = r.headers.get("x-correlation-id")?;
    // Unchanged from before D-87: printable ASCII, at most 128 bytes.
    if value.len() > 128 || !value.bytes().all(|b| b.is_ascii_graphic()) {
        return None;
    }
    // Any credential form the service issues, in any letter case, anywhere in the value.
    if value.to_ascii_lowercase().contains(CREDENTIAL_STEM) {
        return None;
    }
    // The credentials this request carries: its bearer (a spending token, a recovery credential
    // or an operator token, whichever listener), its idempotency key, and a signup's admission
    // token from the body. The value may not contain any of them, nor a piece of the bearer or
    // the admission token; the key is the caller's own text, so only the whole key counts.
    let authorization = header(r, "authorization");
    let bearer = authorization
        .split_once(' ')
        .map_or(authorization, |(_, token)| token)
        .trim();
    let key = header(r, "idempotency-key");
    if contains(value, key) || shares(value, bearer) {
        return None;
    }
    // API-7: no body is read before authentication, except the customer signup route's, which has
    // no authentication and whose handler reads it anyway (WIR-12). API-36 (D-88): it is not
    // parsed here, because the per-source signup allowance has not admitted the request yet; the
    // handler parses it once, after the allowance. Up to three passes over its bytes (D-89)
    // compare the value with any token it carries, whatever its shape, so a token is compared also
    // where the handler refuses the body, and an ordinary value is adopted there as on any other
    // route.
    let path = r.target.split('?').next().unwrap_or(&r.target);
    if !operator && r.method == "POST" && path == "/v1/enrol" && carries(&r.body, value.as_bytes())
    {
        return None;
    }
    Some(value)
}

/// D-88, D-89: whether a signup body carries an admission token that `value` is, contains or
/// shares a `PIECE`-byte piece with. At most three linear passes over the body's bytes, with memory
/// that does not grow with the body (the value's pieces and a filter on them, the lanes of
/// `readings`, one token's first `LONGEST` bytes): no JSON value is built and nothing is
/// allocated. `value` is printable ASCII (the printable rule above), so no piece of it holds white
/// space or a byte outside ASCII.
///
/// 1. The property (D-89). Read the body left to right, and at each backslash either take it for
///    itself (the bytes after it are then read on their own, so a backslash after it makes its own
///    choice) or, where it starts a JSON escape, decode that escape as a JSON string decodes it: a
///    `\u` only with four hex digits after it, as one UTF-16 unit, and `\b`, `\f`, `\n`, `\r`,
///    `\t`, `\"`, `\\`, `\/`. For every such reading, if `PIECE` consecutive bytes of the value
///    occur in the bytes the reading gives, the value is declined. Inside or outside a string,
///    under any quoting, in any member, array, nesting or broken body. `written` follows the
///    reading that takes every backslash for itself; for a body with a backslash, `readings`
///    follows every reading at once.
/// 2. As D-87 compared it, a value that contains a carried token whole after `str::trim`: the text
///    of every string that follows a string spelling `admission_token` and a colon (with JSON
///    white space between), each occurrence, decoded as the strict parser decodes it. This adds
///    only tokens shorter than a piece; an issued one is 146 bytes.
fn carries(body: &[u8], value: &[u8]) -> bool {
    let pieces = Pieces::of(value);
    if pieces.len > 0 {
        match written(body, &pieces) {
            Written::Found => return true,
            // With no backslash, the body as written is the only reading: nothing more to find.
            Written::Escapes if readings(body, value) => return true,
            _ => {}
        }
    }
    Members::new(value).run(body)
}

/// What `written` found.
#[derive(PartialEq)]
enum Written {
    Found,
    Escapes,
    Nothing,
}

/// Pass 1 of `carries`: whether a piece of the value occurs in the body as it is written (the
/// reading that takes every backslash for itself), and if not, whether the body holds a
/// backslash, without which there is no other reading. JSON white space ends a run.
fn written(body: &[u8], pieces: &Pieces) -> Written {
    let mut window = Window::default();
    let mut escapes = false;
    for &b in body {
        if matches!(b, b' ' | b'\t' | b'\n' | b'\r') {
            window.seen = 0;
        } else if window.push(b, pieces) {
            return Written::Found;
        } else {
            escapes |= b == b'\\';
        }
    }
    if escapes {
        Written::Escapes
    } else {
        Written::Nothing
    }
}

/// The longest value compared: the printable rule's limit.
const LONGEST: usize = 128;

/// The member the signup handler consumes (WIR-12).
const MEMBER: &[u8] = b"admission_token";

/// The value's `PIECE`-byte pieces, each read as a big-endian number, sorted, with a bitmap of
/// their last two bytes, so most body bytes cost one bit test: at most 113 pieces and 8 KiB.
struct Pieces {
    sorted: [u128; LONGEST - PIECE + 1],
    len: usize,
    tails: [u64; 1024],
}

impl Pieces {
    fn of(value: &[u8]) -> Self {
        let mut pieces = Self {
            sorted: [0; LONGEST - PIECE + 1],
            len: 0,
            tails: [0; 1024],
        };
        for window in value.windows(PIECE).take(LONGEST - PIECE + 1) {
            let mut piece = [0; PIECE];
            piece.copy_from_slice(window);
            let key = u128::from_be_bytes(piece);
            pieces.sorted[pieces.len] = key;
            pieces.len += 1;
            let tail = (key & 0xffff) as usize;
            pieces.tails[tail / 64] |= 1 << (tail % 64);
        }
        pieces.sorted[..pieces.len].sort_unstable();
        pieces
    }

    fn hit(&self, key: u128) -> bool {
        let tail = (key & 0xffff) as usize;
        self.tails[tail / 64] & (1 << (tail % 64)) != 0
            && self.sorted[..self.len].binary_search(&key).is_ok()
    }
}

/// The last `PIECE` bytes of a run, and how many bytes the run has had.
#[derive(Clone, Copy, Default)]
struct Window {
    last: u128,
    seen: usize,
}

impl Window {
    /// Adds a byte; whether the run's last `PIECE` bytes are a piece of the value.
    fn push(&mut self, byte: u8, pieces: &Pieces) -> bool {
        self.last = (self.last << 8) | u128::from(byte);
        self.seen = self.seen.saturating_add(1);
        self.seen >= PIECE && pieces.hit(self.last)
    }
}

/// The lanes of `readings`, one per prefix of the value: lane `j` is the longest run, shorter
/// than `PIECE`, that ends what some reading has given so far and equals the last bytes of the
/// value's first `j` bytes; 0 when there is none. Lane 0 is always 0.
type Lanes = [u8; LONGEST + 1];

/// A byte that stands for a decoded character outside ASCII: no value holds it, and a character
/// outside ASCII is written only with such bytes, so one is enough to end every run.
const OUTSIDE: u8 = 0x80;

/// Pass 2 of `carries` (D-89), for a body with a backslash: whether some reading of the property
/// gives `PIECE` consecutive bytes of the value. Every reading can reach every byte of the body
/// (take a backslash for itself and the next byte is read next), so the readings differ only in
/// what they gave before a byte, and one set of lanes keeps what matters of all of them. At a
/// backslash that starts an escape, the readings that decode it give its character and go on 2 or
/// 6 bytes further; their lanes wait in `ahead` and join, lane by lane, the lanes of the readings
/// that arrive at that byte by the bytes in between, the longer run kept. A run serves every
/// reading's continuation that a shorter run ending at the same lane serves, so the longest is all
/// a lane needs. Each byte costs one or two updates of the `LONGEST` lanes (a fixed width, whatever
/// the value's length) and at most two joins; a backslash reads at most six bytes ahead. A
/// surrogate pair, joined or not, gives only bytes outside ASCII, which end every run.
fn readings(body: &[u8], value: &[u8]) -> bool {
    let value = Prefixes::of(value);
    let (mut one, mut other) = ([0; LONGEST + 1], [0; LONGEST + 1]);
    let (mut lanes, mut next): (&mut Lanes, &mut Lanes) = (&mut one, &mut other);
    // The lanes of decoded escapes, by the byte they land on, modulo 8 (they land 2 or 6 bytes
    // ahead); `waiting` has bit `i` set while `ahead[i]` holds lanes.
    let mut ahead: [Lanes; 8] = [[0; LONGEST + 1]; 8];
    let mut waiting = 0u8;
    for (at, &b) in body.iter().enumerate() {
        let slot = at % 8;
        if waiting & (1 << slot) != 0 {
            waiting &= !(1 << slot);
            for (lane, waited) in lanes.iter_mut().zip(ahead[slot].iter_mut()) {
                *lane = (*lane).max(*waited);
                *waited = 0;
            }
        }
        if b == b'\\' {
            let escape = match body.get(at..at + 6).and_then(hex_escape) {
                Some(unit) => Some((6, u8::try_from(unit).ok().filter(u8::is_ascii))),
                None => body
                    .get(at + 1)
                    .and_then(|&e| escaped(e))
                    .map(|c| (2, u8::try_from(c).ok())),
            };
            if let Some((length, c)) = escape {
                if advance(lanes, &value, c.unwrap_or(OUTSIDE), next) {
                    return true;
                }
                let landing = (at + length) % 8;
                for (waited, &lane) in ahead[landing].iter_mut().zip(next.iter()) {
                    *waited = (*waited).max(lane);
                }
                waiting |= 1 << landing;
            }
        }
        // The byte for itself, a backslash included.
        if advance(lanes, &value, b, next) {
            return true;
        }
        std::mem::swap(&mut lanes, &mut next);
    }
    false
}

/// The value as `readings` compares it, at the fixed width of `LONGEST` lanes so that each update
/// is one loop of known length: its bytes, and a mask that is 0 past its length, which keeps the
/// lanes there at 0.
struct Prefixes {
    bytes: [u8; LONGEST],
    within: [u8; LONGEST],
}

impl Prefixes {
    fn of(value: &[u8]) -> Self {
        let mut prefixes = Self {
            bytes: [0; LONGEST],
            within: [0; LONGEST],
        };
        for (j, &b) in value.iter().take(LONGEST).enumerate() {
            prefixes.bytes[j] = b;
            prefixes.within[j] = u8::MAX;
        }
        prefixes
    }
}

/// The lanes after one more byte `c` is given: a run ending at lane `j` grows by one into lane
/// `j + 1` where the value's byte `j` is `c`, and every other lane is 0. Whether a run reaches
/// `PIECE`, which is the found piece (the lanes are then left as they are).
fn advance(lanes: &Lanes, value: &Prefixes, c: u8, next: &mut Lanes) -> bool {
    let mut longest = 0;
    for j in 0..LONGEST {
        // All ones where the value's byte is `c` and within its length, else 0.
        let keep = u8::from(value.bytes[j] == c).wrapping_neg() & value.within[j];
        let run = (lanes[j] + 1) & keep;
        next[j + 1] = run;
        longest = longest.max(run);
    }
    usize::from(longest) >= PIECE
}

/// The character a one-character JSON escape stands for: `\` and this byte.
fn escaped(b: u8) -> Option<char> {
    Some(match b {
        b'b' => '\u{8}',
        b'f' => '\u{c}',
        b'n' => '\n',
        b'r' => '\r',
        b't' => '\t',
        b'"' | b'\\' | b'/' => char::from(b),
        _ => return None,
    })
}

#[derive(Clone, Copy, PartialEq)]
enum Phase {
    Leading,
    Text,
    Trailing,
    Impossible,
}

/// A carried token after `str::trim`, kept while the value could still contain it whole:
/// printable ASCII of at most `LONGEST` bytes between white space.
struct Whole {
    text: [u8; LONGEST],
    len: usize,
    phase: Phase,
}

impl Whole {
    fn new() -> Self {
        Self {
            text: [0; LONGEST],
            len: 0,
            phase: Phase::Leading,
        }
    }

    /// Adds a decoded character; `None` stands for bytes that are not UTF-8.
    fn push(&mut self, c: Option<char>) {
        self.phase = match (self.phase, c) {
            (Phase::Impossible, _) => Phase::Impossible,
            (Phase::Leading, Some(c)) if c.is_whitespace() => Phase::Leading,
            (Phase::Leading | Phase::Text, Some(c))
                if c.is_ascii_graphic() && self.len < LONGEST =>
            {
                self.text[self.len] = c as u8;
                self.len += 1;
                Phase::Text
            }
            (Phase::Text | Phase::Trailing, Some(c)) if c.is_whitespace() => Phase::Trailing,
            _ => Phase::Impossible,
        };
    }

    /// Whether `value` contains the whole token. An empty token is absent and contains nothing.
    fn within(&self, value: &[u8]) -> bool {
        matches!(self.phase, Phase::Text | Phase::Trailing)
            && value.windows(self.len).any(|w| w == &self.text[..self.len])
    }
}

/// Where an escape inside a string stands.
#[derive(Clone, Copy)]
enum Escape {
    None,
    Backslash,
    Hex { digits: u8, unit: u32 },
}

/// Between strings: whether the last string spelled `admission_token`, and whether a colon
/// followed it.
#[derive(Clone, Copy, PartialEq)]
enum After {
    Nothing,
    Member,
    Colon,
}

/// Pass 3 of `carries`: the strings that are an `admission_token` member's value, each compared
/// whole with the value.
struct Members<'a> {
    value: &'a [u8],
    found: bool,
    after: After,
    quoted: bool,
    /// Whether the open string is a carried token.
    token: bool,
    /// How much of the open string spells `admission_token`; `None` once it cannot.
    member: Option<usize>,
    whole: Whole,
    escape: Escape,
    high: Option<u32>,
    utf8: [u8; 4],
    have: usize,
    need: usize,
}

impl<'a> Members<'a> {
    fn new(value: &'a [u8]) -> Self {
        Self {
            value,
            found: false,
            after: After::Nothing,
            quoted: false,
            token: false,
            member: Some(0),
            whole: Whole::new(),
            escape: Escape::None,
            high: None,
            utf8: [0; 4],
            have: 0,
            need: 0,
        }
    }

    /// The pass. Runs of white space between tokens and runs of plain characters inside a string
    /// take a short loop; every other byte goes through `byte`.
    fn run(mut self, body: &[u8]) -> bool {
        let mut at = 0;
        while at < body.len() {
            let start = at;
            if !self.quoted {
                while at < body.len() && matches!(body[at], b' ' | b'\t' | b'\n' | b'\r') {
                    at += 1;
                }
                if at > start {
                    continue;
                }
            } else if matches!(self.escape, Escape::None) && self.need == 0 {
                if self.member.is_none()
                    && self.high.is_none()
                    && (!self.token || self.whole.phase == Phase::Impossible)
                {
                    // Nothing more to learn from this string: on to its closing quote. An
                    // escape's next byte is never that quote.
                    while at < body.len() && body[at] != b'"' {
                        at += if body[at] == b'\\' { 2 } else { 1 };
                    }
                    if at > start {
                        continue;
                    }
                } else {
                    while at < body.len()
                        && matches!(body[at], 0x20..=0x7f)
                        && !matches!(body[at], b'"' | b'\\')
                    {
                        at += 1;
                    }
                    if at > start {
                        self.flush_high();
                        self.plain(&body[start..at]);
                        continue;
                    }
                }
            }
            self.byte(body[at]);
            if self.found {
                return true;
            }
            at += 1;
        }
        self.end()
    }

    /// Characters inside a string that are their own bytes.
    fn plain(&mut self, run: &[u8]) {
        self.member = self
            .member
            .filter(|&at| MEMBER.get(at..at + run.len()) == Some(run))
            .map(|at| at + run.len());
        if self.token {
            for &b in run {
                if self.whole.phase == Phase::Impossible {
                    break;
                }
                self.whole.push(Some(char::from(b)));
            }
        }
    }

    fn byte(&mut self, b: u8) {
        if self.quoted {
            return self.inside(b);
        }
        match b {
            b'"' => self.open(),
            b' ' | b'\t' | b'\n' | b'\r' => {}
            b':' if self.after == After::Member => self.after = After::Colon,
            _ => self.after = After::Nothing,
        }
    }

    fn open(&mut self) {
        self.quoted = true;
        self.token = self.after == After::Colon;
        self.after = After::Nothing;
        self.member = Some(0);
        self.whole = Whole::new();
        self.escape = Escape::None;
    }

    fn inside(&mut self, b: u8) {
        if self.need > 0 {
            if b & 0xc0 == 0x80 {
                self.utf8[self.have] = b;
                self.have += 1;
                if self.have == self.need {
                    self.need = 0;
                    let bytes = self.utf8;
                    match std::str::from_utf8(&bytes[..self.have]) {
                        Ok(text) => {
                            self.have = 0;
                            for c in text.chars() {
                                self.character(c);
                            }
                        }
                        Err(_) => self.invalid(),
                    }
                }
                return;
            }
            // A sequence cut short: its bytes are not UTF-8, and this byte starts afresh.
            self.need = 0;
            self.invalid();
        }
        match self.escape {
            Escape::None => match b {
                b'"' => self.close(),
                b'\\' => self.escape = Escape::Backslash,
                0x00..=0x7f => self.character(char::from(b)),
                0xc2..=0xdf => self.start(b, 2),
                0xe0..=0xef => self.start(b, 3),
                0xf0..=0xf4 => self.start(b, 4),
                _ => {
                    self.utf8[0] = b;
                    self.have = 1;
                    self.invalid();
                }
            },
            Escape::Backslash => {
                self.escape = Escape::None;
                let c = match b {
                    b'u' => {
                        self.escape = Escape::Hex { digits: 0, unit: 0 };
                        return;
                    }
                    b'b' => '\u{8}',
                    b'f' => '\u{c}',
                    b'n' => '\n',
                    b'r' => '\r',
                    b't' => '\t',
                    b'"' | b'\\' | b'/' => char::from(b),
                    _ => return self.inside(b),
                };
                self.character(c);
            }
            Escape::Hex { digits, unit } => match char::from(b).to_digit(16) {
                Some(d) if digits < 3 => {
                    self.escape = Escape::Hex {
                        digits: digits + 1,
                        unit: unit * 16 + d,
                    }
                }
                Some(d) => {
                    self.escape = Escape::None;
                    self.unit(unit * 16 + d);
                }
                None => {
                    self.escape = Escape::None;
                    self.inside(b);
                }
            },
        }
    }

    fn start(&mut self, b: u8, need: usize) {
        self.flush_high();
        self.utf8[0] = b;
        self.have = 1;
        self.need = need;
    }

    /// A `\uXXXX` escape: a UTF-16 unit, paired when it is a surrogate.
    fn unit(&mut self, unit: u32) {
        if (0xdc00..0xe000).contains(&unit) {
            let c = self
                .high
                .take()
                .map_or(char::REPLACEMENT_CHARACTER, |high| {
                    char::from_u32(0x10000 + ((high - 0xd800) << 10) + (unit - 0xdc00))
                        .unwrap_or(char::REPLACEMENT_CHARACTER)
                });
            self.push(c);
        } else {
            self.flush_high();
            if (0xd800..0xdc00).contains(&unit) {
                self.high = Some(unit);
            } else {
                self.push(char::from_u32(unit).unwrap_or(char::REPLACEMENT_CHARACTER));
            }
        }
    }

    /// A lone high surrogate, which the strict parser refuses.
    fn flush_high(&mut self) {
        if self.high.take().is_some() {
            self.push(char::REPLACEMENT_CHARACTER);
        }
    }

    fn character(&mut self, c: char) {
        self.flush_high();
        self.push(c);
    }

    fn push(&mut self, c: char) {
        if let Some(at) = self.member {
            let mut buffer = [0; 4];
            let bytes = c.encode_utf8(&mut buffer).as_bytes();
            self.member =
                (MEMBER.get(at..at + bytes.len()) == Some(bytes)).then_some(at + bytes.len());
        }
        if self.token {
            self.whole.push(Some(c));
        }
    }

    /// Bytes of the open string that are not UTF-8, which the strict parser refuses.
    fn invalid(&mut self) {
        self.flush_high();
        self.member = None;
        self.have = 0;
        if self.token {
            self.whole.push(None);
        }
    }

    fn close(&mut self) {
        self.flush_high();
        if self.token && self.whole.within(self.value) {
            self.found = true;
        }
        self.after = if self.member == Some(MEMBER.len()) {
            After::Member
        } else {
            After::Nothing
        };
        self.quoted = false;
    }

    /// After the last byte: a carried token still open is compared as it stands.
    fn end(mut self) -> bool {
        if self.quoted {
            if self.need > 0 {
                self.need = 0;
                self.invalid();
            }
            self.flush_high();
            self.found |= self.token && self.whole.within(self.value);
        }
        self.found
    }
}

/// Six bytes that are a `\uXXXX` escape: its UTF-16 unit.
fn hex_escape(six: &[u8]) -> Option<u32> {
    let [b'\\', b'u', digits @ ..] = six else {
        return None;
    };
    digits
        .iter()
        .try_fold(0, |unit, &d| Some(unit * 16 + char::from(d).to_digit(16)?))
}

/// A piece this long of a carried credential is treated as the credential: an issued one is a
/// public stem and 64 hex characters, so its hex alone, or most of it, is as good as the whole.
const PIECE: usize = 16;

/// Whether `value` contains `secret`. An empty secret is absent and contains nothing.
fn contains(value: &str, secret: &str) -> bool {
    !secret.is_empty() && value.contains(secret)
}

/// Whether `value` contains `secret`, or any `PIECE`-byte piece of `value` occurs in `secret`.
/// `value` is printable ASCII, so byte windows are whole characters.
fn shares(value: &str, secret: &str) -> bool {
    contains(value, secret)
        || (!secret.is_empty()
            && value.len() >= PIECE
            && (0..=value.len() - PIECE).any(|at| secret.contains(&value[at..at + PIECE])))
}

fn header<'a>(r: &'a Request, name: &str) -> &'a str {
    r.headers.get(name).map(String::as_str).unwrap_or("").trim()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    fn request(headers: &[(&str, &str)], body: &str) -> Request {
        request_to("/v1/machines", headers, body)
    }

    fn request_to(target: &str, headers: &[(&str, &str)], body: &str) -> Request {
        Request {
            method: "POST".into(),
            target: target.into(),
            headers: headers
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<BTreeMap<_, _>>(),
            body: body.as_bytes().to_vec(),
        }
    }

    const BEARER: &str = "pvd_s_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const RECOVERY: &str = "pvd_r_fedcba9876543210fedcba9876543210fedcba9876543210fedcba98765432";
    const ADMISSION: &str = "pvd_a_1764900000.00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff.ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100";
    const OPERATOR: &str = "operator-token-0123456789abcdef0123456789abcdef";
    const KEY: &str = "create-key-20261205-a1b2c3";

    fn adopts(correlation: &str, headers: &[(&str, &str)], body: &str) -> bool {
        adopts_at("/v1/machines", correlation, headers, body)
    }

    fn adopts_at(target: &str, correlation: &str, headers: &[(&str, &str)], body: &str) -> bool {
        adopts_on(false, target, correlation, headers, body)
    }

    fn adopts_on(
        operator: bool,
        target: &str,
        correlation: &str,
        headers: &[(&str, &str)],
        body: &str,
    ) -> bool {
        let mut all = headers.to_vec();
        all.push(("x-correlation-id", correlation));
        let r = request_to(target, &all, body);
        let adopted = adopted(&r, operator);
        assert!(adopted.is_none() || adopted == Some(correlation));
        adopted.is_some()
    }

    fn signup(correlation: &str, body: &str) -> bool {
        adopts_at("/v1/enrol", correlation, &[], body)
    }

    // WIR-4/API-28: an ordinary id is adopted as sent; for an absent one the caller makes a new id.
    #[test]
    fn an_ordinary_correlation_id_is_adopted_as_sent() {
        let carried = [
            ("authorization", "Bearer pvd_s_00ff"),
            ("idempotency-key", KEY),
        ];
        for id in [
            "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11",
            "trace.42:span-7",
            &"a".repeat(128),
        ] {
            assert!(adopts(id, &carried, "{}"), "{id}");
        }
        assert_eq!(adopted(&request(&carried, "{}"), false), None);
    }

    // Unchanged before and after D-87: over 128 bytes or not printable ASCII is not adopted.
    #[test]
    fn the_printable_rule_and_the_length_limit_are_unchanged() {
        assert!(!adopts(&"a".repeat(129), &[], ""));
        for id in ["with space", "tab\there", "caf\u{e9}"] {
            assert!(!adopts(id, &[], ""), "{id:?}");
        }
        // As before D-87, an empty value passes both rules and is adopted.
        assert!(adopts("", &[("idempotency-key", KEY)], ""));
    }

    // SEC-3 (D-87): the request's own bearer, whatever its form and listener, equal or contained.
    #[test]
    fn the_requests_bearer_is_never_adopted() {
        for bearer in [BEARER, RECOVERY, OPERATOR] {
            let authorization = format!("Bearer {bearer}");
            let headers = [("authorization", authorization.as_str())];
            assert!(!adopts(bearer, &headers, ""));
            assert!(!adopts(&format!("x-{bearer}-y"), &headers, ""));
        }
        // The operator token has no stem: only the bearer comparison refuses it.
        assert!(adopts(OPERATOR, &[], ""));
        // A token without the `Bearer` scheme, or after another scheme, still counts.
        assert!(!adopts(OPERATOR, &[("authorization", OPERATOR)], ""));
        let basic = format!("Basic   {OPERATOR}");
        assert!(!adopts(OPERATOR, &[("authorization", basic.as_str())], ""));
    }

    // SEC-3 (D-87): the request's idempotency key, equal or contained.
    #[test]
    fn the_requests_idempotency_key_is_never_adopted() {
        let headers = [("idempotency-key", KEY)];
        assert!(!adopts(KEY, &headers, "{}"));
        assert!(!adopts(&format!("trace-{KEY}-1"), &headers, "{}"));
        assert!(adopts("trace-1", &headers, "{}"));
    }

    // SEC-3 (D-87): a signup's admission token, read from the body before anything is printed.
    #[test]
    fn a_signups_admission_token_is_never_adopted() {
        // An issued admission token is longer than 128 bytes, so the length rule alone already
        // kept it out before D-87; its first 128 bytes carry the credential stem, its last 128
        // bytes are a piece of it.
        assert!(ADMISSION.len() > 128);
        let body = format!("{{\"admission_token\":\"{ADMISSION}\"}}");
        assert!(!signup(ADMISSION, &body));
        assert!(!signup(ADMISSION.get(..128).unwrap(), &body));
        let last = ADMISSION.get(ADMISSION.len() - 128..).unwrap();
        assert!(!signup(last, &body));
        // A value with no stem in the body's admission_token field: only the body comparison
        // can refuse it.
        let short = "admission-0123456789";
        let body_short = format!("{{\"admission_token\":\"{short}\"}}");
        assert!(!signup(short, &body_short));
        assert!(!signup(&format!("t-{short}"), &body_short));
        // A body without the field refuses nothing by itself.
        assert!(signup(short, "{\"amount_sats\":60}"));
        // D-88: a body the handler refuses declines only a value that shares something with a
        // token it carries; one that carries none declines nothing (D-87 declined both).
        assert!(signup(short, "{broken"));
        assert!(signup(short, ""));
        let twice = format!("{{\"admission_token\":\"{ADMISSION}\",\"admission_token\":\"x\"}}");
        assert!(!signup(last, &twice));
        assert!(signup("trace-1", &twice));
        // Each occurrence is a token: the short second one is compared whole, as in D-87.
        assert!(!signup("trace-x", &twice));
        let padded = format!("{body}{}", " ".repeat(8192));
        assert!(!signup(last, &padded));
        assert!(signup("trace-1", &padded));
    }

    /// The body limit of `http::read`.
    const LIMIT: usize = 2_097_152;

    /// `body` with white space before its last byte, up to the body limit.
    fn pad_to_limit(body: &str) -> String {
        let (head, tail) = body.split_at(body.len() - 1);
        format!("{head}{}{tail}", " ".repeat(LIMIT - body.len()))
    }

    /// Every character of `text` as a JSON `\u` escape.
    fn escaped(text: &str) -> String {
        text.chars()
            .map(|c| format!("\\u{:04x}", c as u32))
            .collect()
    }

    /// A made-up issued-form token for each run, never one of the constants above.
    fn made_up_token() -> String {
        let hex = || -> String {
            (0..2)
                .map(|_| uuid::Uuid::new_v4().simple().to_string())
                .collect()
        };
        format!("pvd_a_1764900000.{}.{}", hex(), hex())
    }

    /// The body shapes of D-88's requirement 1 and 3, each carrying `token`, by name.
    fn shapes(token: &str) -> Vec<(&'static str, String)> {
        let well = format!("{{\"admission_token\":\"{token}\"}}");
        vec![
            ("well-formed", well.clone()),
            (
                "duplicated, token first",
                format!("{{\"admission_token\":\"{token}\",\"admission_token\":\"made-up\"}}"),
            ),
            (
                "duplicated, token second",
                format!("{{\"admission_token\":\"made-up\",\"admission_token\":\"{token}\"}}"),
            ),
            ("padded to the limit", pad_to_limit(&well)),
            (
                "padded before the member",
                format!(
                    "{{{}\"admission_token\":\"{token}\"}}",
                    " ".repeat(LIMIT - well.len())
                ),
            ),
            (
                "padded inside another member",
                format!(
                    "{{\"padding\":\"{}\",\"admission_token\":\"{token}\"}}",
                    "p".repeat(LIMIT - well.len() - 14)
                ),
            ),
            (
                "not JSON: cut short",
                format!("{{\"admission_token\":\"{token}\""),
            ),
            (
                "not JSON: single quotes",
                format!("{{'admission_token':'{token}'}}"),
            ),
            ("not JSON: a form", format!("admission_token={token}")),
            ("not JSON: the token alone", token.to_string()),
            (
                "a fraction",
                format!("{{\"admission_token\":\"{token}\",\"amount_sats\":1.5}}"),
            ),
            (
                "an out-of-range integer",
                format!("{{\"admission_token\":\"{token}\",\"amount_sats\":9007199254740993}}"),
            ),
            (
                "the token escaped",
                format!("{{\"admission_token\":\"{}\"}}", escaped(token)),
            ),
            (
                "the member's name and the token's hex escaped",
                format!(
                    "{{\"admission\\u005ftoken\":\"{}\"}}",
                    token
                        .chars()
                        .map(|c| if c.is_ascii_hexdigit() {
                            format!("\\u{:04X}", c as u32)
                        } else {
                            c.to_string()
                        })
                        .collect::<String>()
                ),
            ),
            (
                "escaped and not JSON",
                format!("{{'admission_token':\"{}\"", escaped(token)),
            ),
            (
                "nested in another member",
                format!("{{\"profile\":{{\"admission_token\":\"{token}\"}}}}"),
            ),
            // Review round 1 of D-88: shapes the handler refuses without consuming the token.
            (
                "the member's value an array",
                format!("{{\"admission_token\":[\"{token}\"]}}"),
            ),
            (
                "the member's value an object",
                format!("{{\"admission_token\":{{\"v\":\"{token}\"}}}}"),
            ),
            ("the token alone, quoted", format!("\"{token}\"")),
            ("in another member", format!("{{\"token\":\"{token}\"}}")),
            (
                "in another member, beside a literal JSON lacks",
                format!("{{\"token\":\"{token}\",\"amount_sats\":NaN}}"),
            ),
            (
                "escaped in single quotes",
                format!("{{'admission_token':'{}'}}", escaped(token)),
            ),
            (
                "the token's hex unquoted",
                format!("{{\"admission_token\":{}}}", &token["pvd_a_".len()..]),
            ),
        ]
    }

    // D-88, requirements 1 and 3: in every body shape, a value carrying a piece of the token is
    // declined and an ordinary value is adopted. The per-source allowance refuses a request after
    // this decision, so a refused request gets the same answer as these.
    #[test]
    fn every_signup_body_shape_declines_a_token_piece_and_adopts_an_ordinary_id() {
        let token = made_up_token();
        let hex = token.rsplit('.').next().unwrap();
        let piece = &hex[..PIECE];
        let carrying = [
            format!("trace-{piece}-1"),
            hex.to_string(),
            token[token.len() - 128..].to_string(),
        ];
        let ordinary = ["trace-1", "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11", "x"];
        for (name, body) in shapes(&token) {
            assert!(body.len() <= LIMIT, "{name}");
            for id in &carrying {
                assert!(!signup(id, &body), "{name}: a token piece was adopted");
            }
            for id in ordinary {
                assert!(signup(id, &body), "{name}: {id} was not adopted");
            }
            // Fifteen bytes is below the piece length.
            assert!(signup(&piece[..PIECE - 1], &body), "{name}");
        }
        // An empty body carries no token: only the stem rule can decline a value there.
        assert!(signup(piece, ""));
        assert!(signup("trace-1", ""));
        assert!(!signup(&format!("trace-{}", &token[..20]), ""));
    }

    // D-88, review round 2: decoding must hide nothing written plainly. A stray backslash before an
    // unquoted hex token that starts with `b` reads as a backspace when decoded; the body as
    // written still holds the piece.
    #[test]
    fn a_backslash_before_a_token_hides_none_of_it() {
        let token = made_up_token();
        let hex = format!("b{}", &token.rsplit('.').next().unwrap()[1..]);
        // Review round 3: the same with the token's second byte written as a `\u` escape, so the
        // body as written does not hold the piece either.
        let mixed = format!("b{}{}", escaped(&hex[1..2]), &hex[2..]);
        for body in [
            format!("{{\"admission_token\":\\{hex}}}"),
            format!("\\{hex}"),
            format!("{{\"admission_token\":\"\\{hex}\"}}"),
            format!("{{\"admission_token\":\\{mixed}}}"),
            format!("{{\"admission_token\":\"\\{mixed}\"}}"),
            format!("\\f\\{mixed}"),
        ] {
            assert!(!signup(&hex[..PIECE], &body), "{body:?}");
            assert!(signup("trace-1", &body), "{body:?}");
        }
    }

    /// D-89's property, tried the long way for the short bodies of these tests: whether some
    /// reading of `body` gives `piece`, by following every choice at every backslash that could
    /// give the next byte of the piece. It shares no code with `readings`.
    fn in_some_reading(body: &[u8], piece: &[u8]) -> bool {
        fn from(body: &[u8], at: usize, piece: &[u8]) -> bool {
            let Some((&want, rest)) = piece.split_first() else {
                return true;
            };
            let Some(&b) = body.get(at) else {
                return false;
            };
            if b == want && from(body, at + 1, rest) {
                return true;
            }
            if b != b'\\' {
                return false;
            }
            // `\u` and four hex digits, as one UTF-16 unit: only a unit below 0x80 is one byte.
            if let Some(digits) = body.get(at + 2..at + 6) {
                if body[at + 1] == b'u' && digits.iter().all(u8::is_ascii_hexdigit) {
                    let digits = std::str::from_utf8(digits).unwrap();
                    let unit = u32::from_str_radix(digits, 16).unwrap();
                    return unit == u32::from(want) && from(body, at + 6, rest);
                }
            }
            let one = match body.get(at + 1) {
                Some(b'b') => 8,
                Some(b'f') => 12,
                Some(b'n') => b'\n',
                Some(b'r') => b'\r',
                Some(b't') => b'\t',
                Some(&e @ (b'"' | b'\\' | b'/')) => e,
                _ => return false,
            };
            one == want && from(body, at + 2, rest)
        }
        (0..body.len()).any(|at| from(body, at, piece))
    }

    /// Each 16-byte piece of `token` that some reading of `body` gives, with where it starts.
    fn pieces_given<'a>(token: &'a str, body: &str) -> Vec<(usize, &'a str)> {
        (0..=token.len() - PIECE)
            .map(|at| (at, &token[at..at + PIECE]))
            .filter(|(_, piece)| in_some_reading(body.as_bytes(), piece.as_bytes()))
            .collect()
    }

    // D-89, pvr-93xq: a `\u` written just before an admission token's hex digits is taken with four
    // of them as one escape by every reading that decodes it, and a second `\u` escape of one of the
    // token's own characters in the same 16-byte piece splits the piece as written. The reading that
    // takes the stray `\u` for itself and decodes the second escape gives the piece, so an id equal
    // to it is declined. (The strict parser decodes the stray `\u` too, so the handler refuses such
    // a body without consuming the token.)
    #[test]
    fn a_stray_escape_before_a_tokens_hex_hides_none_of_it() {
        let token = made_up_token();
        let signature = token.rfind('.').unwrap() + 1;
        let piece = &token[signature..signature + PIECE];
        // The bead's case, in a string, and the second reported example, outside one.
        let written = format!(
            "\\u{}{}{}",
            &piece[..4],
            escaped(&piece[4..5]),
            &token[signature + 5..]
        );
        let quoted = format!(
            "{{\"admission_token\":\"{}{written}\"}}",
            &token[..signature]
        );
        let unquoted = format!("{{\"admission_token\":{}{written}}}", &token[..signature]);
        for body in [&quoted, &unquoted] {
            assert!(in_some_reading(body.as_bytes(), piece.as_bytes()));
            assert!(!signup(piece, body), "{body:?}");
            assert!(signup("trace-1", body), "{body:?}");
        }
        // The neighbours: the stray escape before each of the four digit groups of a piece at the
        // start of the token's secret text (its nonce), in its middle (the signature's start) and at
        // its end; a stray `\u`, an upper-case `\U` (no JSON escape: its backslash stands for itself
        // in every reading, and the digits after it are read as written) or a two-character escape;
        // then a `\u` escape of the piece's fifth or last byte, or a two-character escape written
        // before the fifth; in a string and outside one. The piece the stray escape stands before is
        // declined wherever a reading gives it, and so is every other piece a reading gives.
        let starts = [17, 82, token.len() - PIECE];
        let strays = ["\\u", "\\U", "\\n", "\\\"", "\\\\", "\\/"];
        let seconds = ["5", "16", "\\n", "\\\"", "\\\\", "\\/"];
        let mut bodies = 0;
        for start in starts {
            for group in 0..4 {
                // At the end, the groups are counted back from the token's last byte.
                let at = if start + PIECE == token.len() {
                    start - 4 * group
                } else {
                    start + 4 * group
                };
                for stray in strays {
                    for second in seconds {
                        let mut text = format!("{}{stray}", &token[..at]);
                        let own = match second {
                            "5" => Some(at + 4),
                            "16" => Some(at + PIECE - 1),
                            _ => None,
                        };
                        for (i, c) in token.char_indices().skip(at) {
                            if own == Some(i) {
                                text.push_str(&escaped(&c.to_string()));
                            } else {
                                if own.is_none() && i == at + 4 {
                                    text.push_str(second);
                                }
                                text.push(c);
                            }
                        }
                        for body in [
                            format!("{{\"admission_token\":\"{text}\"}}"),
                            format!("{{\"admission_token\":{text}}}"),
                        ] {
                            bodies += 1;
                            let given = pieces_given(&token, &body);
                            if own.is_some() {
                                let piece = &token[at..at + PIECE];
                                assert!(given.contains(&(at, piece)), "{body:?}");
                            }
                            for (from, piece) in given {
                                assert!(
                                    carries(body.as_bytes(), piece.as_bytes()),
                                    "{body:?} {from}"
                                );
                            }
                            for id in ["trace-1", "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11"] {
                                assert!(signup(id, &body), "{body:?} {id}");
                            }
                        }
                    }
                }
            }
        }
        assert_eq!(bodies, 3 * 4 * 6 * 6 * 2);
    }

    // D-89: what the readings that mix choices add to D-88's three fixed readings. Each id here is
    // 16 bytes that only a reading taking one backslash for itself and decoding another gives, so
    // D-88 adopted it; the same id is adopted on the body as JSON reads it.
    #[test]
    fn a_piece_of_a_reading_that_mixes_choices_is_declined() {
        let body = "\\u0061\\u0062cdefghijk";
        for id in ["\\u0061bcdefghijk", "a\\u0062cdefghijk"] {
            assert!(in_some_reading(body.as_bytes(), id.as_bytes()), "{id}");
            assert!(!signup(id, body), "{id}");
            assert!(signup(id, "abcdefghijk"), "{id}");
        }
        // Without a backslash in the id: the first `\u` taken for itself, the second decoded.
        let body = "\\u0061bcdefghijk\\u006c";
        assert!(!signup("u0061bcdefghijkl", body));
        assert!(signup("u0061bcdefghijkl", "abcdefghijkl"));
    }

    /// A small fixed-seed generator (SplitMix64), so the property test needs no new dependency and
    /// a failure is the same on every run.
    struct Seeded(u64);

    impl Seeded {
        fn next(&mut self) -> u64 {
            self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let mut z = self.0;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            z ^ (z >> 31)
        }

        fn below(&mut self, n: usize) -> usize {
            (self.next() % n as u64) as usize
        }

        fn hex(&mut self, len: usize) -> String {
            (0..len)
                .map(|_| char::from(b"0123456789abcdef"[self.below(16)]))
                .collect()
        }
    }

    /// How many bodies the property test tries.
    const GENERATED: usize = 600;

    // D-89, the property over generated bodies: a made-up token, its characters written as
    // themselves or as `\u` escapes in either case, with stray backslashes, stray `\u` and `\U`, and
    // stray two-character escapes placed at random at one of five densities, in one of five body
    // shapes. Every 16-byte piece of the token that some reading gives (by `in_some_reading`) is
    // declined, and each ordinary id is adopted. Run with `--nocapture` for the counts and time.
    #[test]
    fn every_token_piece_some_reading_gives_is_declined() {
        let started = std::time::Instant::now();
        let mut random = Seeded(0x93a0_d089_5eed_0001);
        let ordinary = [
            "trace-1",
            "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11",
            "x",
            "fedcba9876543210fedcba98",
            "request.2026-12-06.0001",
        ];
        let (mut pieces, mut given) = (0, 0);
        for n in 0..GENERATED {
            let token = format!(
                "pvd_a_17649{:05}.{}.{}",
                random.below(100_000),
                random.hex(64),
                random.hex(64)
            );
            let odds = [6, 12, 24, 48, 96][random.below(5)];
            let mut text = String::new();
            for c in token.chars() {
                match random.below(odds) {
                    0 => text.push('\\'),
                    1 => text.push_str("\\u"),
                    2 => text.push_str("\\U"),
                    3 => {
                        text.push_str(["\\n", "\\\"", "\\\\", "\\/", "\\t", "\\b"][random.below(6)])
                    }
                    _ => {}
                }
                match random.below(4) {
                    0 => text.push_str(&format!("\\u{:04x}", u32::from(c))),
                    1 => text.push_str(&format!("\\u{:04X}", u32::from(c))),
                    _ => text.push(c),
                }
            }
            let body = match random.below(5) {
                0 => format!("{{\"admission_token\":\"{text}\"}}"),
                1 => format!("{{\"admission_token\":{text}}}"),
                2 => text,
                3 => format!("{{'admission_token':'{text}'}}"),
                _ => format!("{{\"admission_token\":[\"{text}\",1.5]}}"),
            };
            for (i, (at, piece)) in pieces_given(&token, &body).into_iter().enumerate() {
                given += 1;
                assert!(
                    carries(body.as_bytes(), piece.as_bytes()),
                    "body {n} {body:?}: the piece at {at}"
                );
                // Every eighth such piece, one byte short and ended by a byte no reading gives (no
                // body here holds `~`, written or escaped): no reading gives it, and it is adopted,
                // so the scan declines no more than the readings give.
                if i % 8 == 0 {
                    let near = format!("{}~", &piece[1..]);
                    assert!(!carries(body.as_bytes(), near.as_bytes()), "body {n}: {at}");
                }
            }
            pieces += token.len() - PIECE + 1;
            for id in ordinary {
                assert!(signup(id, &body), "body {n} {body:?}: {id}");
            }
        }
        assert!(given > pieces / 10, "{given} of {pieces}");
        eprintln!(
            "D-89 property: {GENERATED} bodies, {pieces} token pieces, {given} given by some \
             reading and declined, {:?}",
            started.elapsed()
        );
    }

    // D-88: a token may stand anywhere in a signup body the handler refuses, so a piece of the
    // value anywhere in the body, escapes decoded, declines the value, also when that text is no
    // token: there requirement 1 wins over requirement 3. Only a body that holds 16 bytes of the
    // value's own text does this; the same value is adopted on the same body without them.
    #[test]
    fn a_value_found_in_the_body_is_declined() {
        let id = "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11";
        assert!(!signup(id, &format!("{{\"note\":\"{id}\"")));
        assert!(!signup(id, &format!("note={id}")));
        assert!(!signup(id, &format!("{{\"note\":\"{id}\"}}")));
        assert!(!signup(id, &format!("{{\"note\":\"{}\"}}", escaped(id))));
        // Escapes are decoded wherever they stand, so the decoded text and what follows it count.
        assert!(!signup(
            "abcdefghijklmn\"}",
            "{\"note\":\"abcdefghijklm\\u006e\"}!"
        ));
        assert!(signup(
            id,
            "{\"note\":\"something else\",\"amount_sats\":1.5}"
        ));
        // A piece shorter than 16 bytes counts nowhere but in a carried token.
        assert!(signup("trace-1", "trace-1 {broken"));
    }

    // D-88: on a body the strict parser accepts with only the member, the scan gives D-87's answer
    // (the parsed member, trimmed, compared whole and by pieces).
    #[test]
    fn the_scan_agrees_with_the_strict_parse_on_accepted_bodies() {
        let token = made_up_token();
        let hex = token.rsplit('.').next().unwrap().to_string();
        let tokens = [
            token.clone(),
            escaped(&token),
            "x".into(),
            " admission-0123456789 ".into(),
            "\\u00a0xyz\\u2003".into(),
            "\u{a0}xyz\u{3000}".into(),
            "ab cd".into(),
            "\\ud83d\\ude00-0123456789abcdef".into(),
            format!("{}\\n", &hex[..20]),
            String::new(),
            "\\\"quoted\\\"\\\\0123456789abcdef".into(),
        ];
        let ids = [
            "trace-1".to_string(),
            "x".into(),
            "trace-x".into(),
            "xyz".into(),
            "admission-0123456789".into(),
            "ab".into(),
            hex[..PIECE].into(),
            format!("t-{}", &hex[3..23]),
            "-0123456789abcdef".into(),
            "\"quoted\"\\0123456789abcdef".into(),
            "quoted".into(),
        ];
        for t in &tokens {
            let body = format!("{{\"admission_token\":\"{t}\"}}");
            let parsed = crate::wire::parse(body.as_bytes()).expect("an accepted body");
            let member = parsed["admission_token"].as_str().unwrap().trim();
            for id in &ids {
                assert_eq!(
                    carries(body.as_bytes(), id.as_bytes()),
                    shares(id, member),
                    "{t:?} {id:?}"
                );
            }
        }
    }

    /// How many times the cost test times each body: three when optimized, for its figures; once
    /// in an unoptimized build (the repository's check), where it only checks the answers (D-89).
    const TIMINGS: usize = if cfg!(debug_assertions) { 1 } else { 3 };

    /// Times `carries` on `body` for an ordinary value (adopted after the whole pass) and a token
    /// piece (declined where it is met), beside the strict parse of the same body, and prints the
    /// three. Whether the body is accepted is the strict parser's answer.
    fn cost(name: &str, body: &str, piece: &str) {
        // The fastest of three runs of each, so a busy host disturbs the figures less.
        fn fastest<T>(run: impl Fn() -> T) -> (T, std::time::Duration) {
            let mut best = None;
            let mut result = None;
            for _ in 0..TIMINGS {
                let started = std::time::Instant::now();
                result = Some(run());
                let took = started.elapsed();
                best = Some(best.map_or(took, |b: std::time::Duration| b.min(took)));
            }
            (result.unwrap(), best.unwrap())
        }
        let ordinary = "0198c1c2-6b7a-7d3e-9f10-2a4c6e8b0d11";
        let (adopted, whole) = fastest(|| !carries(body.as_bytes(), ordinary.as_bytes()));
        let (declined, met) = fastest(|| carries(body.as_bytes(), piece.as_bytes()));
        let (accepted, strict) = fastest(|| crate::wire::parse(body.as_bytes()).is_ok());
        assert!(adopted && declined, "{name}");
        eprintln!(
            "D-88 cost, {name}: {} bytes; decision {whole:?} (ordinary id, whole body), \
             {met:?} (token piece); strict parse {strict:?} (accepted: {accepted})",
            body.len()
        );
    }

    // D-88, requirement 2: the decision on bodies at the size limit, one pass with no parse and
    // no allocation, beside the strict parse it replaces. Run with `--nocapture` to see times.
    #[test]
    fn the_decision_on_a_body_at_the_limit_against_the_strict_parse() {
        let token = made_up_token();
        let piece = format!("trace-{}", &token[token.len() - 40..]);
        for (name, body) in shapes(&token) {
            if body.len() >= LIMIT - 64 {
                cost(name, &body, &piece);
            }
        }
        // The token after a long run of white space or another member's text.
        let tail = format!("\"admission_token\":\"{token}\"}}");
        let spaces = format!("{{{}{tail}", " ".repeat(LIMIT - tail.len() - 1));
        cost("white space, then the token", &spaces, &piece);
        let text = format!("{{\"p\":\"{}\",{tail}", "p".repeat(LIMIT - tail.len() - 8));
        cost("another member's text, then the token", &text, &piece);
        // Many small members: the strict parse builds a map of them, the decision reads them.
        let mut members = format!("{{{}", &tail[..tail.len() - 1]);
        let mut count = 0;
        while members.len() < LIMIT - 32 {
            members.push_str(&format!(",\"m{count}\":0"));
            count += 1;
        }
        members.push('}');
        cost(&format!("{count} members"), &members, &piece);
        // Not JSON: an open string of escapes, every one decoded, the token at its end.
        let escapes = format!(
            "\"{}{}",
            "\\u0061".repeat((LIMIT - token.len() - 1) / 6),
            token
        );
        cost("escapes, not JSON, then the token", &escapes, &piece);
        // D-89: the worst bodies for `readings`, with a 128-byte value whose runs come close to a
        // piece and never reach one, so every byte updates all 128 lanes and nothing ends early:
        // every byte a backslash (each one starts a `\\` escape whose lanes land two bytes on),
        // and `\u` escapes back to back (each one's lanes land six bytes on).
        // Unoptimized, where these bodies take seconds each, a sixteenth of the limit checks the
        // same answers; the figures come from an optimized run at the limit.
        let size = if cfg!(debug_assertions) {
            LIMIT / 16
        } else {
            LIMIT
        };
        let near = |c: char| -> String {
            format!("{}x", c.to_string().repeat(PIECE - 1)).repeat(LONGEST / PIECE)
        };
        worst("backslashes only", &"\\".repeat(size), &near('\\'));
        let units = format!("\"{}\"", "\\u0061".repeat((size - 2) / 6));
        worst("`\\u` escapes only, in a string", &units, &near('a'));
        let units = "\\u005c".repeat(size / 6);
        worst("`\\u005c` (a backslash) escapes only", &units, &near('\\'));
    }

    /// Times `carries` on `body` for `value`, which it must adopt after reading the whole body,
    /// beside the strict parse of the same body, and prints the two (D-89).
    fn worst(name: &str, body: &str, value: &str) {
        assert_eq!(value.len(), LONGEST);
        let mut best = std::time::Duration::MAX;
        let mut strict = std::time::Duration::MAX;
        for _ in 0..TIMINGS {
            let started = std::time::Instant::now();
            assert!(!carries(body.as_bytes(), value.as_bytes()), "{name}");
            best = best.min(started.elapsed());
            let started = std::time::Instant::now();
            let accepted = crate::wire::parse(body.as_bytes()).is_ok();
            strict = strict.min(started.elapsed());
            std::hint::black_box(accepted);
        }
        eprintln!(
            "D-89 cost, {name}: {} bytes; decision {best:?} (a 128-byte value, whole body); \
             strict parse {strict:?}",
            body.len()
        );
    }

    // API-7 (D-87): no body is read but the customer listener's signup route's.
    #[test]
    fn only_the_customer_signup_body_is_read() {
        let short = "admission-0123456789";
        let body = format!("{{\"admission_token\":\"{short}\"}}");
        assert!(adopts(short, &[], &body));
        assert!(adopts(short, &[], "{broken"));
        assert!(adopts_at("/v1/recovery/revoke", short, &[], &body));
        assert!(!adopts_at("/v1/enrol?x=1", short, &[], &body));
        // The operator listener authenticates first, so it reads no body here.
        assert!(adopts_on(true, "/v1/enrol", short, &[], &body));
        assert!(adopts_on(true, "/v1/enrol", short, &[], "{broken"));
        let mut get = request_to("/v1/enrol", &[("x-correlation-id", short)], &body);
        get.method = "GET".into();
        assert_eq!(adopted(&get, false), Some(short));
    }

    // SEC-3 (D-87): a piece of 16 bytes or more of a carried secret counts as the secret.
    #[test]
    fn a_piece_of_a_carried_secret_is_never_adopted() {
        let authorization = format!("Bearer {BEARER}");
        let headers = [("authorization", authorization.as_str())];
        let hex = BEARER.strip_prefix("pvd_s_").unwrap();
        assert!(!adopts(hex, &headers, ""));
        assert!(!adopts(&hex[10..26], &headers, ""));
        assert!(!adopts(&format!("trace-{}", &hex[..20]), &headers, ""));
        // Fifteen bytes is below the piece length.
        assert!(adopts(&hex[..15], &headers, ""));
        // The first 128 bytes of a long operator token.
        let long = format!("operator-{}", "0123456789abcdef".repeat(10));
        let authorization = format!("Bearer {long}");
        let headers = [("authorization", authorization.as_str())];
        assert!(!adopts(&long[..128], &headers, ""));
        // The idempotency key is the caller's own text: only the whole key counts, so an id that
        // shares part of it (a date, a service name) is still adopted.
        let headers = [("idempotency-key", KEY)];
        assert!(adopts(&KEY[2..20], &headers, ""));
        assert!(adopts("req-20261205-a1b2c3-trace", &headers, ""));
    }

    // SEC-3 (D-87): any value carrying a credential stem, in any letter case and at any position,
    // also when it is no real credential and the request carries nothing.
    #[test]
    fn a_value_with_a_credential_prefix_is_never_adopted() {
        for id in [
            "pvd_s_made-up",
            "pvd_r_made-up",
            "pvd_a_made-up",
            "PVD_S_made-up",
            "trace-pvd_x-pvd_r_1",
            "pvd_",
        ] {
            assert!(!adopts(id, &[], ""), "{id}");
        }
        assert!(adopts("pvd-s-not-a-stem", &[], ""));
    }

    // An empty or blank credential header compares as absent, so it refuses nothing.
    #[test]
    fn empty_credentials_refuse_nothing() {
        let headers = [("authorization", "Bearer "), ("idempotency-key", "  ")];
        assert!(adopts("trace-1", &headers, "{\"admission_token\":\"\"}"));
    }
}
