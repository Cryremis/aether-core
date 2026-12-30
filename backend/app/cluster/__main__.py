"""python -m app.cluster migrate | worker | scheduler"""
import argparse
import asyncio
import json
import logging
from pathlib import Path

from app.cluster.database import close_pools, schema
from app.core.config import settings
from app.services.runtime_guard import validate_cluster
from app.services.store import store_service


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["migrate", "worker", "scheduler", "restore-artifact", "import-sqlite",
                                            "set-tenant", "tenant-report", "pending", "resolve", "rollout",
                                            "stale-jobs", "reconcile-job"])
    parser.add_argument("--limit", type=int)
    parser.add_argument("--rate", type=int, default=0)
    parser.add_argument("--allow", action="append", default=[])
    parser.add_argument("--revision", type=int)
    parser.add_argument("--reason")
    parser.add_argument("--tenant")
    parser.add_argument("--weight", type=int)
    parser.add_argument("--max-queued", type=int)
    parser.add_argument("--max-active", type=int)
    parser.add_argument("--daily-tokens", type=int)
    parser.add_argument("--run-id")
    parser.add_argument("--job-id")
    parser.add_argument("--resolution")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--sessions", type=Path)
    parser.add_argument("--workspace")
    parser.add_argument("--path")
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if not settings.clustered:
        parser.error("Set RUNTIME_ROLE and RUNTIME_POSTGRES_DSN explicitly")
    validate_cluster()
    try:
        if args.command in {"set-tenant", "tenant-report", "pending", "resolve", "rollout",
                            "stale-jobs", "reconcile-job"}:
            from app.cluster import quota, recovery, rollout
            schema()
            try:
                if args.command == "rollout":
                    if args.limit is not None:
                        rollout.configure(limit=args.limit, rate=args.rate, tenants=args.allow,
                                          revision=args.revision, reason=args.reason)
                    elif args.allow or args.rate or args.revision is not None or args.reason:
                        parser.error("Specify --limit to change rollout")
                    print(json.dumps(rollout.status()))
                elif args.command == "set-tenant":
                    if None in (args.weight, args.max_queued, args.max_active, args.daily_tokens):
                        parser.error("Set --weight, --max-queued, --max-active and --daily-tokens explicitly")
                    quota.set_policy(args.tenant, weight=args.weight, max_queued=args.max_queued,
                                     max_active=args.max_active, daily_tokens=args.daily_tokens)
                elif args.command == "tenant-report":
                    print(json.dumps(quota.tenant_report(args.tenant)))
                elif args.command == "resolve":
                    recovery.resolve(args.run_id, args.resolution)
                elif args.command == "stale-jobs":
                    print(json.dumps(recovery.stale_jobs()))
                elif args.command == "reconcile-job":
                    recovery.reconcile_job(args.job_id, args.resolution)
                else:
                    print(json.dumps(recovery.pending(), default=str))
            except ValueError as exc:
                parser.error(str(exc))
            return
        if args.command == "import-sqlite":
            from app.cluster.import_sqlite import transfer
            if not args.source or not args.sessions:
                parser.error("Provide --source and --sessions from a frozen backup")
            counts = transfer(args.source, args.sessions)
            print(f"Imported {sum(counts.values())} rows across {len(counts)} tables")
            return
        if args.command == "restore-artifact":
            from app.cluster.objects import restore
            if not all((settings.runtime_s3_bucket, args.workspace, args.path, args.destination)):
                parser.error("Set RUNTIME_S3_BUCKET and provide --workspace, --path, --destination")
            schema()
            restore(args.workspace, args.path, args.destination)
            return
        if args.command == "migrate":
            schema(migrate=True)
            if not store_service.get_user_by_username(settings.auth_system_admin_username):
                if not settings.auth_system_admin_password or settings.auth_system_admin_password == "admin123456":
                    parser.error("Set AUTH_SYSTEM_ADMIN_PASSWORD before bootstrapping")
                store_service._seed_default_users()
            if not store_service.get_platform_by_key("standalone"):
                store_service._seed_standalone_platform()
            return
        if settings.runtime_role != args.command:
            parser.error("RUNTIME_ROLE must match command")
        from app.cluster.worker import serve
        schema()
        asyncio.run(serve())
    finally:
        close_pools()


if __name__ == "__main__":
    main()
