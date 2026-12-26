//! Synthetic, disposable database. Never publish this module to a game server.
use spacetimedb::{ReducerContext, Table};

#[spacetimedb::table(accessor = payload, public)]
pub struct Payload {
    #[primary_key]
    id: u32,
    value: String,
}

#[spacetimedb::table(accessor = receipt, public)]
pub struct Receipt {
    #[primary_key]
    id: u32,
}

#[spacetimedb::reducer(init)]
pub fn init(ctx: &ReducerContext) {
    ctx.db.payload().insert(Payload {
        id: 0,
        value: "initial".into(),
    });
}

#[spacetimedb::reducer]
pub fn fill(ctx: &ReducerContext, start: u32, count: u32, width: u32) -> Result<(), String> {
    if start == 0 || !(16..=262_144).contains(&width) || count > 4_194_304 / width {
        return Err("invalid batch".into());
    }
    for id in start..start.checked_add(count).ok_or("ID overflow")? {
        // fmt's width is limited to u16, but the byte-limit case uses 256 KiB blobs.
        let digits = id.to_string();
        let mut value = "0".repeat(width as usize - digits.len());
        value.push_str(&digits);
        ctx.db.payload().insert(Payload { id, value });
    }
    Ok(())
}

#[spacetimedb::reducer]
pub fn record(ctx: &ReducerContext, id: u32) {
    // Mutate a previously captured row and replace its blob, not just append.
    ctx.db.payload().id().update(Payload {
        id: 0,
        value: format!("{id:04096}"),
    });
    ctx.db.receipt().insert(Receipt { id });
}
