#!/usr/bin/env python3
"""Run the external TestFlight beta over the App Store Connect API.

External testers are people outside the App Store Connect team: they get an email
invite, install with the TestFlight app, and only ever see builds that are in their
group *and* have passed Beta App Review. This script does the parts of that which
otherwise mean clicking through App Store Connect:

    setup        create the external group, and check the Test Information that
                 Beta App Review needs is filled in
    distribute   wait for an uploaded build to finish processing, set its
                 "What to Test", submit it for Beta App Review and add it to the
                 group (testflight.yml runs this after every upload)
    invite       add someone to the group by email; TestFlight emails the invite
    testers      list the group's testers and how far each has got

Credentials are the same App Store Connect API key the build workflows use:

    export APP_STORE_CONNECT_API_KEY_ID=...
    export APP_STORE_CONNECT_ISSUER_ID=...
    export APP_STORE_CONNECT_API_KEY_CONTENT="$(cat AuthKey_XXX.p8)"

    PSPClassifieds/Tools/testflight.py setup
    PSPClassifieds/Tools/testflight.py invite someone@example.com --name "Jane Doe"
    PSPClassifieds/Tools/testflight.py testers

See "TestFlight testers" in PSPClassifieds/README.md.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bootstrap_signing import AppStoreConnect, Failure, load_api  # noqa: E402

DEFAULT_BUNDLE_ID = "com.psp.classifieds"
DEFAULT_GROUP = os.environ.get("TESTFLIGHT_EXTERNAL_GROUP") or "Public Beta"
WHATS_NEW_LIMIT = 4000  # App Store Connect's cap on "What to Test"

# buildBetaDetail.externalBuildState, grouped by what distribute does about each.
STATES_IN_REVIEW = {"WAITING_FOR_BETA_REVIEW", "IN_BETA_REVIEW"}
STATES_APPROVED = {"BETA_APPROVED", "READY_FOR_BETA_TESTING", "IN_BETA_TESTING"}

TEST_INFORMATION_HINT = (
    "Beta App Review needs the app's Test Information filled in first: App Store "
    "Connect → TestFlight → Test Information (beta app description, feedback email, "
    "and Beta App Review contact details plus a sign-in the reviewer can use). Run "
    "`testflight.py setup` to see what is missing."
)


def log(message: str) -> None:
    print(message, flush=True)


# The TestFlight Testers workflow sets this: the repository is public, so its
# Actions logs are too, and testers' emails and names stay out of them.
REDACT = os.environ.get("TESTFLIGHT_REDACT") == "1"


def show_email(email: str) -> str:
    if not REDACT:
        return email
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def show_name(name: str) -> str:
    if not REDACT:
        return name
    return " ".join(f"{part[:1]}." for part in name.split())


# --- lookups ---------------------------------------------------------------------


def find_app(api: AppStoreConnect, bundle_id: str) -> dict:
    # filter[bundleId] matches prefixes too (com.psp.classifieds.widget), so the
    # exact match is picked out here.
    response = api.request("GET", "/v1/apps", params={"filter[bundleId]": bundle_id})
    for app in response.get("data", []):
        if app["attributes"].get("bundleId") == bundle_id:
            return app
    raise Failure(
        f"no App Store Connect app has bundle ID {bundle_id}. Create the app record "
        "in App Store Connect → Apps first."
    )


def find_group(api: AppStoreConnect, app_id: str, name: str) -> dict | None:
    response = api.request(
        "GET",
        "/v1/betaGroups",
        params={"filter[app]": app_id, "filter[name]": name, "limit": "200"},
    )
    for group in response.get("data", []):
        if group["attributes"].get("name") == name:
            return group
    return None


def require_external_group(group: dict | None, name: str) -> dict:
    if group is None:
        raise Failure(
            f'there is no TestFlight group named "{name}". Run `testflight.py setup` '
            "to create it, or pass --group with the name of an existing one."
        )
    if group["attributes"].get("isInternalGroup"):
        raise Failure(
            f'"{name}" is an internal group, which only App Store Connect users can '
            "join. External testers need an external group: pick another name."
        )
    return group


def find_build(api: AppStoreConnect, app_id: str, build_number: str) -> dict | None:
    response = api.request(
        "GET",
        "/v1/builds",
        params={
            "filter[app]": app_id,
            "filter[version]": build_number,
            "filter[preReleaseVersion.platform]": "IOS",
            "limit": "1",
        },
    )
    builds = response.get("data", [])
    return builds[0] if builds else None


def external_state(api: AppStoreConnect, build_id: str) -> str:
    response = api.request("GET", f"/v1/builds/{build_id}/buildBetaDetail")
    return response["data"]["attributes"].get("externalBuildState", "UNKNOWN")


def find_tester(api: AppStoreConnect, email: str) -> dict | None:
    response = api.request(
        "GET", "/v1/betaTesters", params={"filter[email]": email, "limit": "200"}
    )
    for tester in response.get("data", []):
        if (tester["attributes"].get("email") or "").lower() == email.lower():
            return tester
    return None


# --- commands --------------------------------------------------------------------


def command_setup(api: AppStoreConnect, args: argparse.Namespace) -> None:
    app = find_app(api, args.bundle_id)
    group = find_group(api, app["id"], args.group)
    if group is None:
        group = api.request(
            "POST",
            "/v1/betaGroups",
            body={
                "data": {
                    "type": "betaGroups",
                    "attributes": {"name": args.group},
                    "relationships": {"app": {"data": {"type": "apps", "id": app["id"]}}},
                }
            },
        )["data"]
        log(f'Created the external TestFlight group "{args.group}".')
    else:
        require_external_group(group, args.group)
        log(f'The external TestFlight group "{args.group}" already exists.')

    log("\nTest Information that Beta App Review checks:")
    problems = 0

    localizations = api.request(
        "GET", f"/v1/apps/{app['id']}/betaAppLocalizations"
    ).get("data", [])
    if not localizations:
        log("  ✗ Beta app description and feedback email: none set")
        problems += 1
    for localization in localizations:
        attributes = localization["attributes"]
        locale = attributes.get("locale", "?")
        for field, label in (
            ("description", "beta app description"),
            ("feedbackEmail", "feedback email"),
        ):
            value = attributes.get(field)
            problems += 0 if value else 1
            shown = ("set" if field == "description" else value) if value else "missing"
            log(f"  {'✓' if value else '✗'} {label} ({locale}): {shown}")

    review = api.request("GET", f"/v1/apps/{app['id']}/betaAppReviewDetail")["data"]["attributes"]
    contact = all(
        review.get(field)
        for field in ("contactFirstName", "contactLastName", "contactPhone", "contactEmail")
    )
    log(f"  {'✓' if contact else '✗'} Beta App Review contact name, phone and email")
    problems += 0 if contact else 1
    # The app opens on a Park Slope Parents login, so the reviewer needs one.
    sign_in = bool(review.get("demoAccountRequired") and review.get("demoAccountName"))
    log(f"  {'✓' if sign_in else '✗'} Sign-in information for the reviewer")
    problems += 0 if sign_in else 1

    if problems:
        log(
            "\nFill in the ✗ items in App Store Connect → TestFlight → Test Information. "
            "The reviewer needs a Park Slope Parents login, because the app opens on one."
        )
    else:
        log("\nAll set: builds can be submitted for Beta App Review.")


def command_distribute(api: AppStoreConnect, args: argparse.Namespace) -> None:
    app = find_app(api, args.bundle_id)
    group = require_external_group(find_group(api, app["id"], args.group), args.group)

    # A build takes a few minutes to show up in the API after the upload finishes,
    # then usually 5–30 minutes to process.
    deadline = time.monotonic() + args.timeout * 60
    while True:
        build = find_build(api, app["id"], args.build)
        state = build["attributes"].get("processingState") if build else "NOT_FOUND"
        if state == "VALID":
            break
        if state in ("FAILED", "INVALID"):
            raise Failure(
                f"build {args.build} failed processing ({state}). App Store Connect "
                "emails the account holder the reason."
            )
        if time.monotonic() > deadline:
            raise Failure(
                f"build {args.build} still isn't processed after {args.timeout} minutes "
                f"(last state: {state}). Run this again later to pick it up."
            )
        now = datetime.now(timezone.utc).strftime("%H:%M:%S")
        log(f"{now}  build {args.build}: {state.lower().replace('_', ' ')}, checking again in {args.interval}s")
        time.sleep(args.interval)
    log(f"Build {args.build} has finished processing.")

    if args.whats_new and args.whats_new.strip():
        set_whats_new(api, build["id"], args.whats_new, args.locale)
        log(f'Set "What to Test" for {args.locale}.')

    state = external_state(api, build["id"])
    if state == "READY_FOR_BETA_SUBMISSION":
        try:
            api.request(
                "POST",
                "/v1/betaAppReviewSubmissions",
                body={
                    "data": {
                        "type": "betaAppReviewSubmissions",
                        "relationships": {
                            "build": {"data": {"type": "builds", "id": build["id"]}}
                        },
                    }
                },
            )
        except Failure as error:
            raise Failure(f"{error}\n\n{TEST_INFORMATION_HINT}", status=error.status) from None
        log("Submitted for Beta App Review.")
    elif state in STATES_IN_REVIEW:
        log(f"Already submitted for Beta App Review ({state}).")
    elif state in STATES_APPROVED:
        log(f"Already approved for external testing ({state}).")
    elif state == "MISSING_EXPORT_COMPLIANCE":
        raise Failure(
            "the build is waiting on the export compliance question. Info.plist should "
            "set ITSAppUsesNonExemptEncryption to false; answer it in App Store Connect "
            "for this build."
        )
    elif state == "BETA_REJECTED":
        raise Failure(
            "Beta App Review rejected this version. App Store Connect → TestFlight has "
            "the reviewer's notes; fix it and ship a new build."
        )
    else:
        raise Failure(f"the build can't be submitted for Beta App Review while it is {state}.")

    # Adding a build to an external group is what puts it in front of those testers,
    # as soon as review approves it. Adding one that is already there is a no-op.
    api.request(
        "POST",
        f"/v1/betaGroups/{group['id']}/relationships/builds",
        body={"data": [{"type": "builds", "id": build["id"]}]},
    )
    log(f'Added build {args.build} to "{args.group}".')

    final = external_state(api, build["id"])
    if final in STATES_APPROVED:
        log(f'Testers in "{args.group}" can install it now.')
    else:
        log(f'Testers in "{args.group}" get it once Beta App Review approves it ({final}).')


def set_whats_new(api: AppStoreConnect, build_id: str, text: str, locale: str) -> None:
    text = text.strip()[:WHATS_NEW_LIMIT]
    existing = api.request("GET", f"/v1/builds/{build_id}/betaBuildLocalizations").get("data", [])
    for localization in existing:
        if localization["attributes"].get("locale") == locale:
            api.request(
                "PATCH",
                f"/v1/betaBuildLocalizations/{localization['id']}",
                body={
                    "data": {
                        "type": "betaBuildLocalizations",
                        "id": localization["id"],
                        "attributes": {"whatsNew": text},
                    }
                },
            )
            return
    api.request(
        "POST",
        "/v1/betaBuildLocalizations",
        body={
            "data": {
                "type": "betaBuildLocalizations",
                "attributes": {"locale": locale, "whatsNew": text},
                "relationships": {"build": {"data": {"type": "builds", "id": build_id}}},
            }
        },
    )


def command_invite(api: AppStoreConnect, args: argparse.Namespace) -> None:
    emails = [email.strip() for email in args.email]
    for email in emails:
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            raise Failure(f"{show_email(email)!r} doesn't look like an email address")

    app = find_app(api, args.bundle_id)
    group = require_external_group(find_group(api, app["id"], args.group), args.group)

    for email in emails:
        tester = find_tester(api, email)
        if tester is not None:
            # Already a tester of this team (another group, or another app), so join
            # the existing record to the group rather than creating a duplicate.
            api.request(
                "POST",
                f"/v1/betaGroups/{group['id']}/relationships/betaTesters",
                body={"data": [{"type": "betaTesters", "id": tester["id"]}]},
            )
            log(f'{show_email(email)} was already a tester; added them to "{args.group}".')
            continue

        attributes = {"email": email}
        first, _, last = (args.name or "").strip().partition(" ")
        if first:
            attributes["firstName"] = first
        if last.strip():
            attributes["lastName"] = last.strip()
        api.request(
            "POST",
            "/v1/betaTesters",
            body={
                "data": {
                    "type": "betaTesters",
                    "attributes": attributes,
                    "relationships": {
                        "betaGroups": {"data": [{"type": "betaGroups", "id": group["id"]}]}
                    },
                }
            },
        )
        log(f'Invited {show_email(email)} to "{args.group}". TestFlight emails them the invite.')


def command_testers(api: AppStoreConnect, args: argparse.Namespace) -> None:
    app = find_app(api, args.bundle_id)
    group = require_external_group(find_group(api, app["id"], args.group), args.group)
    testers = api.request(
        "GET", f"/v1/betaGroups/{group['id']}/betaTesters", params={"limit": "200"}
    ).get("data", [])
    if not testers:
        log(f'"{args.group}" has no testers yet.')
        return
    log(f'"{args.group}" has {len(testers)} tester{"s" if len(testers) != 1 else ""}:')
    for tester in sorted(testers, key=lambda t: (t["attributes"].get("email") or "").lower()):
        attributes = tester["attributes"]
        name = " ".join(filter(None, (attributes.get("firstName"), attributes.get("lastName"))))
        state = (attributes.get("state") or "?").lower().replace("_", " ")
        log(f"  {show_email(attributes.get('email') or '?'):<40} {state:<12} {show_name(name)}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--key-file", help="read the App Store Connect .p8 from this path instead of the environment"
    )
    parser.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID)
    parser.add_argument(
        "--group",
        default=DEFAULT_GROUP,
        help="the external TestFlight group (default: $TESTFLIGHT_EXTERNAL_GROUP, else %(default)r)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup = subparsers.add_parser(
        "setup", help="create the external group and check the Test Information"
    )
    setup.set_defaults(handler=command_setup)

    distribute = subparsers.add_parser(
        "distribute", help="send an uploaded build to the external group"
    )
    distribute.add_argument("--build", required=True, help="the build number (CFBundleVersion)")
    distribute.add_argument("--whats-new", help='"What to Test" text for testers')
    distribute.add_argument(
        "--whats-new-file", type=Path, help='read "What to Test" from this file'
    )
    distribute.add_argument("--locale", default="en-US")
    distribute.add_argument(
        "--timeout", type=int, default=45, help="minutes to wait for processing (default: 45)"
    )
    distribute.add_argument("--interval", type=int, default=30, help=argparse.SUPPRESS)
    distribute.set_defaults(handler=command_distribute)

    invite = subparsers.add_parser("invite", help="add people to the external group by email")
    invite.add_argument("email", nargs="+")
    invite.add_argument("--name", help="their name, as given on the signup form")
    invite.set_defaults(handler=command_invite)

    testers = subparsers.add_parser("testers", help="list the external group's testers")
    testers.set_defaults(handler=command_testers)

    args = parser.parse_args(argv)
    if getattr(args, "whats_new_file", None):
        args.whats_new = args.whats_new_file.read_text()
    if args.command == "invite" and args.name and len(args.email) > 1:
        parser.error("--name only makes sense with a single email")

    api = load_api(args)
    try:
        args.handler(api, args)
    finally:
        api.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Failure as failure:
        print(f"error: {failure}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
