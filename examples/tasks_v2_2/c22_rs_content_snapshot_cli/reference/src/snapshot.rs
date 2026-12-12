use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    fs::{self, File},
    io::{self, BufReader, Read, Write},
    os::unix::ffi::OsStrExt,
    path::{Component, Path, PathBuf},
};

pub const CHUNK: usize = 128 * 1024;
pub type Hash = [u8; 32];
pub type Catalog = BTreeMap<String, Tree>;
pub type Tree = BTreeMap<PathBuf, Entry>;

#[derive(Debug, PartialEq, Eq)]
pub enum Entry {
    Directory,
    File { size: u64, chunks: Vec<Hash> },
}

pub fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub fn capture(
    source: &Path,
    mut put: impl FnMut(Hash, &[u8]) -> io::Result<()>,
) -> io::Result<Tree> {
    fn walk(
        root: &Path,
        dir: &Path,
        tree: &mut Tree,
        buffer: &mut [u8],
        put: &mut impl FnMut(Hash, &[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        for item in fs::read_dir(dir)? {
            let item = item?;
            let path = item.path();
            let relative = path
                .strip_prefix(root)
                .expect("walk stays below root")
                .to_owned();
            let kind = item.file_type()?;
            if kind.is_dir() {
                tree.insert(relative, Entry::Directory);
                walk(root, &path, tree, buffer, put)?;
            } else if kind.is_file() {
                let mut input = BufReader::new(File::open(&path)?);
                let mut chunks = Vec::new();
                let mut size = 0u64;
                loop {
                    let mut len = 0;
                    while len < buffer.len() {
                        let n = input.read(&mut buffer[len..])?;
                        if n == 0 {
                            break;
                        }
                        len += n;
                    }
                    if len == 0 {
                        break;
                    }
                    let data = &buffer[..len];
                    let hash = digest(data);
                    put(hash, data)?;
                    chunks.push(hash);
                    size += len as u64;
                }
                tree.insert(relative, Entry::File { size, chunks });
            } else {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("unsupported source entry: {}", path.display()),
                ));
            }
        }
        Ok(())
    }
    let mut tree = Tree::new();
    walk(source, source, &mut tree, &mut vec![0; CHUNK], &mut put)?;
    Ok(tree)
}

pub fn expected_len(size: u64, index: usize) -> usize {
    (size - index as u64 * CHUNK as u64).min(CHUNK as u64) as usize
}

// Length-prefixed records preserve raw Unix names (including non-UTF-8 and newlines).
const MAGIC: &[u8] = b"csnap\x01";

pub fn encode(catalog: &Catalog, mut out: impl Write) -> io::Result<()> {
    fn count(out: &mut impl Write, n: usize) -> io::Result<()> {
        let n = u32::try_from(n).map_err(|_| invalid("too many catalog records"))?;
        out.write_all(&n.to_le_bytes())
    }
    fn bytes(out: &mut impl Write, data: &[u8]) -> io::Result<()> {
        count(out, data.len())?;
        out.write_all(data)
    }
    out.write_all(MAGIC)?;
    count(&mut out, catalog.len())?;
    for (id, tree) in catalog {
        bytes(&mut out, id.as_bytes())?;
        count(&mut out, tree.len())?;
        for (path, entry) in tree {
            bytes(&mut out, path.as_os_str().as_bytes())?;
            match entry {
                Entry::Directory => out.write_all(&[0])?,
                Entry::File { size, chunks } => {
                    out.write_all(&[1])?;
                    out.write_all(&size.to_le_bytes())?;
                    count(&mut out, chunks.len())?;
                    for hash in chunks {
                        out.write_all(hash)?;
                    }
                }
            }
        }
    }
    Ok(())
}

pub fn decode(mut input: &[u8]) -> io::Result<Catalog> {
    fn take<'a>(input: &mut &'a [u8], n: usize) -> io::Result<&'a [u8]> {
        let (head, tail) = input
            .split_at_checked(n)
            .ok_or_else(|| invalid("truncated catalog"))?;
        *input = tail;
        Ok(head)
    }
    fn count(input: &mut &[u8]) -> io::Result<usize> {
        Ok(u32::from_le_bytes(take(input, 4)?.try_into().unwrap()) as usize)
    }
    fn bytes<'a>(input: &mut &'a [u8]) -> io::Result<&'a [u8]> {
        let n = count(input)?;
        take(input, n)
    }
    if take(&mut input, MAGIC.len())? != MAGIC {
        return Err(invalid("invalid catalog header"));
    }
    let mut catalog = Catalog::new();
    for _ in 0..count(&mut input)? {
        let id =
            std::str::from_utf8(bytes(&mut input)?).map_err(|_| invalid("invalid catalog ID"))?;
        let mut tree = Tree::new();
        for _ in 0..count(&mut input)? {
            let path = Path::new(OsStr::from_bytes(bytes(&mut input)?));
            if path.as_os_str().is_empty()
                || path.as_os_str().as_bytes().contains(&0)
                || !path.components().all(|c| matches!(c, Component::Normal(_)))
            {
                return Err(invalid("invalid path in catalog"));
            }
            let entry = match take(&mut input, 1)?[0] {
                0 => Entry::Directory,
                1 => {
                    let size = u64::from_le_bytes(take(&mut input, 8)?.try_into().unwrap());
                    let len = count(&mut input)?;
                    if len as u64 != size.div_ceil(CHUNK as u64) {
                        return Err(invalid("invalid chunk count in catalog"));
                    }
                    let data = take(
                        &mut input,
                        len.checked_mul(32)
                            .ok_or_else(|| invalid("chunk count overflow"))?,
                    )?;
                    let chunks = data
                        .chunks_exact(32)
                        .map(|hash| hash.try_into().unwrap())
                        .collect();
                    Entry::File { size, chunks }
                }
                _ => return Err(invalid("invalid entry kind in catalog")),
            };
            if tree.insert(path.to_owned(), entry).is_some() {
                return Err(invalid("duplicate path in catalog"));
            }
        }
        for path in tree.keys() {
            if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
                if tree.get(parent) != Some(&Entry::Directory) {
                    return Err(invalid("missing parent in catalog"));
                }
            }
        }
        if catalog.insert(id.to_owned(), tree).is_some() {
            return Err(invalid("duplicate snapshot ID in catalog"));
        }
    }
    if !input.is_empty() {
        return Err(invalid("trailing bytes in catalog"));
    }
    Ok(catalog)
}

pub fn referenced(catalog: &Catalog) -> BTreeSet<String> {
    catalog
        .values()
        .flat_map(|tree| tree.values())
        .filter_map(|entry| match entry {
            Entry::File { chunks, .. } => Some(chunks),
            Entry::Directory => None,
        })
        .flatten()
        .map(hex)
        .collect()
}

pub fn hex(hash: &Hash) -> String {
    const HEX: &[u8] = b"0123456789abcdef";
    let mut text = String::with_capacity(64);
    for &b in hash {
        text.push(HEX[(b >> 4) as usize] as char);
        text.push(HEX[(b & 15) as usize] as char);
    }
    text
}

// SHA-256 (FIPS 180-4). No tool invocations, platform crypto, or external crates.
pub fn digest(data: &[u8]) -> Hash {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    fn block(state: &mut [u32; 8], data: &[u8]) {
        let mut w = [0u32; 64];
        for (i, bytes) in data.chunks_exact(4).enumerate() {
            w[i] = u32::from_be_bytes(bytes.try_into().unwrap());
        }
        for i in 16..64 {
            let x = w[i - 15];
            let y = w[i - 2];
            w[i] = w[i - 16]
                .wrapping_add(x.rotate_right(7) ^ x.rotate_right(18) ^ (x >> 3))
                .wrapping_add(w[i - 7])
                .wrapping_add(y.rotate_right(17) ^ y.rotate_right(19) ^ (y >> 10));
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
        for i in 0..64 {
            let t1 = h
                .wrapping_add(e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25))
                .wrapping_add((e & f) ^ (!e & g))
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let t2 = (a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22))
                .wrapping_add((a & b) ^ (a & c) ^ (b & c));
            [a, b, c, d, e, f, g, h] = [t1.wrapping_add(t2), a, b, c, d.wrapping_add(t1), e, f, g];
        }
        for (sum, term) in state.iter_mut().zip([a, b, c, d, e, f, g, h]) {
            *sum = sum.wrapping_add(term);
        }
    }
    let mut state = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let blocks = data.chunks_exact(64);
    let remainder = blocks.remainder();
    for bytes in blocks {
        block(&mut state, bytes);
    }
    let mut tail = [0u8; 128];
    tail[..remainder.len()].copy_from_slice(remainder);
    tail[remainder.len()] = 0x80;
    let length = if remainder.len() >= 56 { 128 } else { 64 };
    tail[length - 8..length].copy_from_slice(&(data.len() as u64 * 8).to_be_bytes());
    for bytes in tail[..length].chunks_exact(64) {
        block(&mut state, bytes);
    }
    let mut hash = [0; 32];
    for (bytes, word) in hash.chunks_exact_mut(4).zip(state) {
        bytes.copy_from_slice(&word.to_be_bytes());
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_known_answers() {
        assert_eq!(
            hex(&digest(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            hex(&digest(
                b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
            )),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }
}
