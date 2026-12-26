//! Own the bytes for one committed offset, never page guards or live table references.
//! The snapshot lockfile remains held until the normal sync and manifest commit finish.
use std::io;
use std::sync::atomic::{AtomicU64, Ordering};

use spacetimedb_fs_utils::dir_trie::{CountCreated, DirTrie};

use crate::common::ObjectWriter;
use crate::{ObjectType, ParentRepo, RepoAndManifest, SnapshotError, WritableSnapshot};

// Shared across databases. Oversized objects and overflow still use the ordinary
// synchronous writer; memory pressure must never cause a snapshot to omit a row.
pub(super) const LIMIT_BYTES: u64 = 1024 * 1024 * 1024;
static RESERVED: AtomicU64 = AtomicU64::new(0);

pub(super) struct Writes {
    pub(super) parent: Option<ParentRepo>,
    objects: Vec<(ObjectType, Vec<u8>)>,
    count: CountCreated,
    remaining: u64,
    reserved: u64,
    descriptors: u64,
}

impl Writes {
    pub(super) fn new(budget_bytes: u64) -> Self {
        Self {
            parent: None,
            objects: Vec::new(),
            count: CountCreated::default(),
            remaining: budget_bytes,
            reserved: 0,
            descriptors: 0,
        }
    }

    fn reserve(&mut self, size: u64, descriptors: u64) -> bool {
        if size > self.remaining {
            return false;
        }
        if RESERVED
            .try_update(Ordering::Relaxed, Ordering::Relaxed, |used| {
                used.checked_add(size)?
                    .checked_add(descriptors)
                    .filter(|total| *total <= LIMIT_BYTES)
            })
            .is_err()
        {
            return false;
        }
        self.remaining -= size;
        self.reserved += size;
        self.descriptors += descriptors;
        true
    }

    // Charge unused slots too. Grow geometrically, reserving against the same
    // process-wide limit as payloads before requesting any more vector storage.
    fn reserve_slot(&mut self) -> bool {
        if self.objects.len() < self.objects.capacity() {
            return true;
        }
        let slots = self.objects.len().max(4);
        let bytes = slots as u64 * size_of::<(ObjectType, Vec<u8>)>() as u64;
        if !self.reserve(0, bytes) {
            return false;
        }
        if self.objects.try_reserve_exact(slots).is_err() {
            self.descriptors -= bytes;
            RESERVED.fetch_sub(bytes, Ordering::Relaxed);
            return false;
        }
        true
    }

    pub(super) fn finish(mut self, target: &WritableSnapshot) -> Result<(), SnapshotError> {
        let RepoAndManifest::V1 { manifest, repo } = &target.inner else {
            unreachable!("only V1 captures defer object writes");
        };
        let immediate = self.count.objects_hardlinked + self.count.objects_written;
        for (object, bytes) in self.objects.drain(..) {
            let (dest, source) = match object {
                ObjectType::Page(_) => repo.page_stores(self.parent.as_ref()),
                ObjectType::Blob(_) => repo.blob_stores(self.parent.as_ref()),
                ObjectType::Snapshot => unreachable!("manifest is committed separately"),
            };
            self.count
                .write_object(dest, source, object, bytes.len() as u64, || Ok(bytes))
                .map_err(|cause| SnapshotError::WriteObject {
                    ty: object,
                    dest_repo: dest.root().to_path_buf(),
                    source_repo: source.map(|store| store.root().to_path_buf()),
                    cause,
                })?;
        }
        log::info!(
            "[{}] SNAPSHOT {:0>20}: Hardlinked {} objects and wrote {} objects \
             ({} bytes staged, {immediate} objects handled inline)",
            manifest.database_identity,
            manifest.tx_offset,
            self.count.objects_hardlinked,
            self.count.objects_written,
            self.reserved,
        );
        Ok(())
    }
}

impl Drop for Writes {
    fn drop(&mut self) {
        RESERVED.fetch_sub(self.reserved + self.descriptors, Ordering::Relaxed);
    }
}

impl ObjectWriter for Writes {
    fn write_object<B: AsRef<[u8]>>(
        &mut self,
        repo: &DirTrie,
        parent: Option<&DirTrie>,
        object: ObjectType,
        estimated_bytes: u64,
        contents: impl FnOnce() -> io::Result<B>,
    ) -> io::Result<()> {
        if estimated_bytes > self.remaining || !self.reserve_slot() {
            return self.count.write_object(repo, parent, object, estimated_bytes, contents);
        }
        let data = contents()?;
        let bytes = data.as_ref();
        let mut copy = Vec::new();
        if copy.try_reserve_exact(bytes.len()).is_ok() && self.reserve(bytes.len() as u64, 0) {
            copy.extend_from_slice(bytes);
            self.objects.push((object, copy));
            return Ok(());
        }
        self.count
            .write_object(repo, parent, object, estimated_bytes, || Ok(data))
    }
}
