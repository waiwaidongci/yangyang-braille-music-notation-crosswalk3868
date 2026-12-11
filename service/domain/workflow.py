"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import intake, locator, projection, semantics, verify, lottery


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    lottery.setup(db)


ACTIONS = {
    'stage-music-crosswalk': intake.stage,
    'publish-music-notation': projection.project,
    'trace-braille-music-symbol': locator.search,
    'check-notation-round-trips': verify.run,
    'record-score-symbol-trace': locator.keep,
    'show-music-contexts': semantics.symbol_controls,
    'translate-localized-score-line': semantics.localized_score_line,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
    'preview-source-correction': projection.preview,
    'publication-omissions': projection.omissions,
    'source-history': projection.timeline,
    'publication-coverage': projection.coverage_by_edition,
    'browse-source-scope': locator.browse,
    'read-reading-trace': locator.trace_details,
    'replay-reading-trace': locator.replay,
    'review-reading-trace': locator.review,
    'compare-lookup-window': locator.lookup_window,
    'open-reading-traces': locator.open_traces,
    'read-integrity-report': verify.inspect,
    'compare-integrity-reports': verify.compare,
    'list-integrity-reports': verify.listings,
    'open-repair-case': verify.open_case,
    'resolve-repair-case': verify.finish_case,
    'track-recurring-findings': verify.recurring_issues,
    **lottery.ACTIONS,
}

REPLAY_ACTIONS = set()
