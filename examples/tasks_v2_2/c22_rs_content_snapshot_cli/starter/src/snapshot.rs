use std::{
    collections::{BTreeMap, BTreeSet, hash_map::DefaultHasher},
    fs::{self, File},
    hash::{Hash, Hasher},
    io::{self, BufRead, BufReader, Write},
    path::{Path, PathBuf},
};

#[derive(PartialEq, Eq)]
pub enum Entry {
    Directory,
    File(Vec<String>),
}
pub type Tree = BTreeMap<PathBuf, Entry>;
pub type Catalog = BTreeMap<String, Tree>;

pub fn bad() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid snapshot index")
}

pub fn address(bytes: &[u8]) -> String {
    let mut hash = DefaultHasher::new();
    bytes.hash(&mut hash);
    format!("{:016x}", hash.finish())
}

pub fn capture(root: &Path, chunks: &Path) -> io::Result<Tree> {
    fn visit(root: &Path, dir: &Path, chunks: &Path, tree: &mut Tree) -> io::Result<()> {
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            let path = entry.path();
            let relative = path.strip_prefix(root).unwrap().to_owned();
            let name = relative.to_str().ok_or_else(bad)?;
            if name.contains(['\n', '\r', '\t']) {
                return Err(bad());
            }
            let kind = entry.file_type()?;
            if kind.is_dir() {
                tree.insert(relative, Entry::Directory);
                visit(root, &path, chunks, tree)?;
            } else if kind.is_file() {
                let mut refs = Vec::new();
                for bytes in fs::read(path)?.chunks(128 * 1024) {
                    let hash = address(bytes);
                    let object = chunks.join(&hash);
                    if !object.try_exists()? {
                        fs::write(object, bytes)?;
                    }
                    refs.push(hash);
                }
                tree.insert(relative, Entry::File(refs));
            } else {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "unsupported source entry",
                ));
            }
        }
        Ok(())
    }
    let mut tree = Tree::new();
    visit(root, root, chunks, &mut tree)?;
    Ok(tree)
}

pub fn hashes(tree: &Tree) -> impl Iterator<Item = &str> {
    tree.values()
        .filter_map(|entry| match entry {
            Entry::File(hashes) => Some(hashes.iter().map(String::as_str)),
            Entry::Directory => None,
        })
        .flatten()
}

pub fn read_index(path: &Path) -> io::Result<Catalog> {
    let mut lines = BufReader::new(File::open(path)?).lines();
    let total = number(&lines.next().ok_or_else(bad)??)?;
    let mut catalog = Catalog::new();
    for _ in 0..total {
        let header = lines.next().ok_or_else(bad)??;
        let (id, len) = header.split_once('\t').ok_or_else(bad)?;
        let mut tree = Tree::new();
        for _ in 0..number(len)? {
            let line = lines.next().ok_or_else(bad)??;
            let (kind, fields) = line.split_once('\t').ok_or_else(bad)?;
            let (path, entry) = match kind {
                "d" => (fields, Entry::Directory),
                "f" => {
                    let (path, hashes) = fields.split_once('\t').ok_or_else(bad)?;
                    (
                        path,
                        Entry::File(hashes.split_ascii_whitespace().map(str::to_owned).collect()),
                    )
                }
                _ => return Err(bad()),
            };
            if tree.insert(path.into(), entry).is_some() {
                return Err(bad());
            }
        }
        if catalog.insert(id.to_owned(), tree).is_some() {
            return Err(bad());
        }
    }
    if let Some(line) = lines.next() {
        line?;
        return Err(bad());
    }
    Ok(catalog)
}

fn number(text: &str) -> io::Result<usize> {
    text.parse().map_err(|_| bad())
}

pub fn write_index(path: &Path, catalog: &Catalog) -> io::Result<()> {
    let mut out = File::create(path)?;
    writeln!(out, "{}", catalog.len())?;
    for (id, tree) in catalog {
        writeln!(out, "{id}\t{}", tree.len())?;
        for (path, entry) in tree {
            match entry {
                Entry::Directory => writeln!(out, "d\t{}", path.display())?,
                Entry::File(chunks) => {
                    writeln!(out, "f\t{}\t{}", path.display(), chunks.join(" "))?
                }
            }
        }
    }
    out.flush()
}

pub fn live_chunks(catalog: &Catalog) -> BTreeSet<&str> {
    catalog.values().flat_map(hashes).collect()
}
