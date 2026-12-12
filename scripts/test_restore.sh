#!/bin/sh
# Pipe into the disposable mongo:7 service in compose.test.yml, never a live server.
set -eu
grep -q ' /data/db tmpfs ' /proc/mounts || { echo 'Requires tmpfs test database'; exit 1; }
export DRILL="questly_drill_$(date +%s)_$$"
root=$(mktemp -d)
mongosh --quiet --eval '
  const check = require("assert").strict;
  const registry = db.getSiblingDB(process.env.DRILL);
  check.equal(0, registry.families.countDocuments());
  for (const i of [1, 2]) {
    const id = new ObjectId(), kid = new ObjectId();
    registry.families.insertOne({_id:id, status:"active", sample:i});
    const family = db.getSiblingDB(registry.getName() + "_f_" + id.toHexString());
    family.users.insertOne({_id:kid, role:"kid", points:80*i-30});
    family.quest_claims.insertOne({kid_id:kid, status:"pending", points:10*i});
    family.transactions.createIndex({idempotency_key:1}, {unique:true});
    family.transactions.insertMany([
      {kid_id:kid, kind:"parent_award", delta:80*i, idempotency_key:"a"},
      {kid_id:kid, kind:"redeem", delta:-30, idempotency_key:"b"}
    ]);
    family.redemptions.insertOne({kid_id:kid, status:"pending", cost:30});
    family.pets.insertOne({kid_id:kid, hp:75+i, max_hp:100});
  }
'
# The fixtures are quiescent. Only dump our three databases to the disposable container.
families=$(mongosh --quiet --eval '
  const check = require("assert").strict;
  const registry = db.getSiblingDB(process.env.DRILL);
  print(registry.families.find().toArray().map(f=>registry.getName()+"_f_"+f._id.toHexString()).join(" "));
')
for source in "$DRILL" $families; do
  mongodump --quiet --gzip --db="$source" --archive="$root/$source.gz"
  mongorestore --quiet --stopOnError --gzip --archive="$root/$source.gz" \
    --nsFrom="$source.*" --nsTo="copy_$source.*"
done
mongosh --quiet --eval '
  const check = require("assert").strict;
  const restored = db.getSiblingDB("copy_"+process.env.DRILL);
  check.equal(2, restored.families.countDocuments({status:"active"}));
  for (const row of restored.families.find().toArray()) {
    const suffix = "_f_" + row._id.toHexString();
    const family = db.getSiblingDB(restored.getName() + suffix);
    const original = db.getSiblingDB(process.env.DRILL + suffix);
    for (const name of ["users","transactions","quest_claims","redemptions","pets"]) {
      const snapshot = source => EJSON.stringify(source.getCollection(name).find().sort({_id:1}).toArray());
      check.equal(snapshot(original), snapshot(family));
    }
    const kid = family.users.findOne({role:"kid"});
    const balance = family.transactions.find({kid_id:kid._id}).toArray().reduce((n,t)=>n+t.delta,0);
    check.equal(80*row.sample-30, balance);
    check.equal(kid.points, balance);
    check.equal(1, family.quest_claims.countDocuments({kid_id:kid._id,status:"pending"}));
    check.equal(1, family.redemptions.countDocuments({kid_id:kid._id,status:"pending",cost:30}));
    check.equal(75+row.sample, family.pets.findOne({kid_id:kid._id}).hp);
    check(family.transactions.getIndexes().some(index=>index.unique && index.key.idempotency_key===1));
  }
  print("Verified restored registry and two isolated family databases");
'
