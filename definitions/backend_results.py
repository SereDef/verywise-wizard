"""
Locate, parse and read vertex-wise results
==========================================
Everything in this module is data: no colormaps, no figures, no nilearn.plotting.

Pipeline
--------
resolve_resdir      : local path or (public) GitHub folder URL -> local directory
detect_models       : walk the directory -> {group: DataFrame(group, model, hemi, meas)}
detect_terms        : read stack_names.txt -> {stack_number: stack_name}
summary_results     : one model.summary.yml's per-term results, whichever
                      shape the verywise version that wrote it used
detect_fit_maps     : which per-vertex fit statistics a model wrote
extract_results     : read the .mgh maps for one model/term/measure -> VWResult
cluster_stats       : per-cluster size and beta summaries -> DataFrame
compute_overlap     : combine two VWResults -> (info, overlap maps)
"""

import fnmatch
import glob
import os
import re
import shutil
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd
import nibabel as nb

from shiny import ui

here = Path(__file__).parent

HEMIS = ('left', 'right')

# Measures whose name contains a dot, so they cannot be split on '.' naively
SPECIAL_MEAS_NAMES = ('area.pial', 'w_g.pct', 'white.H', 'white.K')

_GITHUB_FOLDER_RE = r"https://github.com/([^/]+)/([^/]+)/tree/([^/]+)/(.*)"
_GITHUB_FOLDER_CACHE = {}


# ===== LOCATE THE RESULTS =====================================================

def resolve_resdir(resdir):
    """Return a local directory for `resdir`, downloading it first if needed."""
    if os.path.isdir(resdir):
        return resdir

    if re.match(_GITHUB_FOLDER_RE, resdir):
        return download_github_folder(resdir)

    # A relative path should also work when the app is not started from its own
    # directory, which is how it runs once deployed
    if not os.path.isabs(resdir):
        from_app_root = os.path.normpath(os.path.join(here.parent, resdir))
        if os.path.isdir(from_app_root):
            return from_app_root

    # (Handle other cases: zip, repo, etc.)
    raise ValueError(f'Folder specified in path does not exist: {resdir}')


def download_github_folder(github_url, download_loc=here.parent, github_token=None):
    """
    Download a folder from a public GitHub repo to a local directory.
    github_url: e.g. https://github.com/user/repo/tree/main/path/to/folder
    Returns the local path to the downloaded folder.
    """
    import requests

    if github_url in _GITHUB_FOLDER_CACHE:
        return _GITHUB_FOLDER_CACHE[github_url]

    m = re.match(_GITHUB_FOLDER_RE, github_url)
    if not m:
        raise ValueError('URL must be of the form '
                         'https://github.com/user/repo/tree/branch/path/to/folder')
    user, repo, branch, folder_path = m.groups()

    api_url = f'https://api.github.com/repos/{user}/{repo}/contents/{folder_path}?ref={branch}'

    folder_local = Path(download_loc) / 'tmp_results'  # todo folder name
    if folder_local.is_dir():
        shutil.rmtree(folder_local, ignore_errors=True)
    os.makedirs(folder_local)

    if github_token is None:
        github_token = os.environ.get('GITHUB_TOKEN')
    headers = {'Authorization': f'token {github_token}'} if github_token else {}

    def download_contents(api_url, local_dir, print_progress=True):
        resp = requests.get(api_url, headers=headers)
        resp.raise_for_status()
        contents = resp.json()

        with ui.Progress(min=0, max=len(contents)) as p:
            for e, file_info in enumerate(contents):
                prefix = 'Downloading ' if print_progress else ''
                p.set(value=e + 1,
                      message=f"{prefix}[{e + 1}/{len(contents)}]: {file_info['name']}...")

                if file_info['type'] == 'dir':
                    subfolder_local = os.path.join(local_dir, file_info['name'])
                    os.makedirs(subfolder_local, exist_ok=True)
                    download_contents(file_info['url'], subfolder_local, print_progress=False)

                elif file_info['type'] == 'file':
                    file_resp = requests.get(file_info['download_url'])
                    file_resp.raise_for_status()
                    with open(os.path.join(local_dir, file_info['name']), 'wb') as f:
                        f.write(file_resp.content)

    download_contents(api_url, folder_local)

    _GITHUB_FOLDER_CACHE[github_url] = folder_local

    return folder_local


# ===== PARSE THE DIRECTORY STRUCTURE ==========================================

def parse_directory_structure(resdir):
    """Recursively find all coefficient .mgh files, including nested directories."""
    return [os.path.join(root, f)
            for root, _, filenames in os.walk(resdir)
            for f in filenames if f.endswith('coef.mgh')]


# ===== MODEL SUMMARIES ========================================================
# verywise >= 1.3 writes one <hemi>.<measure>.model.summary.yml per model, with
# the formula, the sample, the fit and -- most usefully -- how many clusters
# each term produced. QDECR writes none, and neither did older verywise runs,
# so everything built on these has to cope with their absence.

# run_vw_meta() names its summary differently from every other pipeline, so
# both suffixes are looked for. What is inside is the same shape either way.
SUMMARY_SUFFIXES = ('.model.summary.yml', '.meta.summary.yml')


@lru_cache(maxsize=256)
def read_model_summary(path):
    """One summary file as nested dicts, or None if it cannot be read."""
    import yaml  # only needed where summaries exist, so imported late

    try:
        with open(path) as f:
            return yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as err:
        print(f'[verywise-wizard] ignoring unreadable summary {path}: {err}',
              flush=True)
        return None


def find_model_summaries(resdir, results_format):
    """
    Every summary file under `resdir`, keyed as {'group/model': {(meas, hemi)}}.

    The keys match what the rest of the app calls a model, so a summary can be
    looked up straight from a selection.
    """
    if results_format != 'verywise':
        return {}

    summaries = {}

    for root, _, filenames in os.walk(resdir):
        for name in sorted(filenames):
            if not name.endswith(SUMMARY_SUFFIXES):
                continue

            summary = read_model_summary(os.path.join(root, name))
            if summary is None:
                continue

            # Keyed exactly as detect_models names a model
            group, model = split_model_path(root, resdir)
            hemi, meas = parse_verywise_filenames(name)

            summaries.setdefault(f'{group}/{model}', {})[(meas, hemi)] = summary

    return summaries


def model_summaries(all_results, which_model):
    """Every summary for one model, keyed by (measure, hemisphere)."""
    return all_results.get('summaries', {}).get(which_model, {})


# Up to verywise 1.3.8 the per-term results sat directly under `results`. From
# 1.3.9 a run that applied a cluster-wise correction nests them under the
# method that produced them -- 'mcz' (Monte Carlo) or 'rft' (random field
# theory) -- so that two corrections can be reported side by side. A run with
# no cluster-wise correction still reports the terms directly, since there is
# no method to attribute them to, and those terms carry coefficient summaries
# but no cluster counts.
#
# TFCE is listed here too, even though it is not one of the corrections
# `results` is keyed by: it reports its clusters in a section of its own, in
# the same per-term shape, so `summary_results` can read it as one more method.
CLUSTER_METHODS = ('mcz', 'rft', 'tfce')


def applied_corrections(summary):
    """
    What `multiple_testing_correction` says actually ran, always as a list.

    verywise records what it applied rather than what was asked for, so this
    is also where a Monte Carlo request that fell back to random field theory
    shows up. Written by yaml as a bare string when only one ran.
    """
    applied = (summary or {}).get('multiple_testing_correction')

    if isinstance(applied, str):
        return [applied] if applied else []

    return list(applied or [])


def summary_results(summary):
    """
    One summary's per-term results, whichever shape they were written in.

    Returns (method, {term: result}), where `method` names the cluster-wise
    correction the cluster counts belong to, or None where the terms were
    summarised without one.
    """
    summary = summary or {}
    results = summary.get('results') or {}

    by_method = {method: terms for method, terms in results.items()
                 if method in CLUSTER_METHODS and isinstance(terms, dict)}

    # TFCE's own section, which reports the same thing per term
    tfce = summary.get('tfce_results')
    if isinstance(tfce, dict) and tfce:
        by_method.setdefault('tfce', tfce)

    if not by_method:
        # verywise 1.3.8 or older, or a run with no cluster-wise correction at
        # all: the terms sit directly under `results`, carrying coefficient
        # summaries but no cluster counts
        return None, results

    # Where several corrections ran, the one the summary lists first is the one
    # the app describes -- and the one whose cluster map `result_paths` picks
    # up for a bare 'cws', since MASK_PATTERNS tries them in the same order.
    preferred = ([m for m in applied_corrections(summary) if m in by_method]
                 + [m for m in CLUSTER_METHODS if m in by_method])

    return preferred[0], by_method[preferred[0]]


# What each badge stands for, spelled out as a tooltip
MODEL_KIND_NAMES = {
    'lm': 'linear model, fitted per vertex (run_vw_lm)',
    'lmm': 'linear mixed model, fitted per vertex with lme4 (run_vw_lmm)',
    'flmm': 'linear mixed model, solved in closed form (run_vw_fastlmm)',
    'meta': 'meta-analysis across studies (run_vw_meta)',
    'fed': 'linear mixed model, federated across sites (run_vw_fed_aggr)',
}

# The fit statistics only a model with random effects can report, so finding
# one of them in `model_fit` says lme4 fitted this
LMM_FIT_KEYS = ('Singular fits', 'ICC', 'Conditional R²', 'Marginal R²')


def model_kind(summary):
    """
    Which run_vw_* function produced this, as (tag, description), or None.

    Only three of the pipelines write a `model_type`, so this goes mostly by
    the keys that one pipeline writes and no other does. The checks are
    ordered, because the signals overlap: a federated run carries the same
    closed-form machinery as run_vw_fastlmm(), and so describes the same
    variance-ratio grid.

    None where there is nothing to go on -- QDECR writes no summary at all,
    and neither did verywise before 1.3.
    """
    summary = summary or {}
    if not summary:
        return None

    def kind(tag):
        return tag, MODEL_KIND_NAMES[tag]

    # run_vw_meta() pools study estimates, so it describes no model of its own
    if 'meta_method' in summary or 'n_studies' in summary:
        return kind('meta')

    # run_vw_fed_aggr() is the only pipeline that knows about sites
    if 'n_sites' in summary or 'sites' in summary:
        return kind('fed')

    # run_vw_fastlmm() searches a grid of variance ratios, and is the only
    # pipeline left that reports one
    if ('lambda_search' in summary
            or 'closed form' in str(summary.get('model_type') or '')):
        return kind('flmm')

    # run_vw_lmm() fits one lme4 model per vertex. `n_groups` counts the levels
    # of each grouping factor here, but is a single number in the closed-form
    # pipelines, so it is the shape that tells them apart -- with the fit
    # summary as a second, independent signal.
    fit = summary.get('model_fit') or {}
    if (isinstance(summary.get('n_groups'), dict)
            or any(key in fit for key in LMM_FIT_KEYS)):
        return kind('lmm')

    # Nothing random left to find, so this is a single-level model.
    # `residual_df` is the giveaway for one written before `model_type` was.
    if summary.get('model_type') == 'linear model' or 'residual_df' in summary:
        return kind('lm')

    return None


def models_kind(summaries):
    """
    One kind for a whole model, from the first of its summaries that names one.

    Every map of one model came out of the same call, so one speaks for all.
    """
    for summary in summaries.values():
        kind = model_kind(summary)
        if kind is not None:
            return kind

    return None


def cluster_method(summaries):
    """
    The cluster-wise correction behind a model's counts, or None.

    Taken from the first summary that names one: every map of one model was
    corrected the same way.
    """
    for summary in summaries.values():
        method, _results = summary_results(summary)
        if method is not None:
            return method

    return None


def terms_without_clusters(all_results, which_model, which_meas):
    """
    The terms that found nothing in either hemisphere, for one measure.

    Taken from the summaries, so this costs no file reading: knowing it up
    front is what lets the app grey those terms out instead of drawing an
    empty brain for them. Empty where there are no summaries (QDECR, or
    verywise before 1.3), which simply leaves every term selectable.
    """
    summaries = model_summaries(all_results, which_model)

    found = {}
    for (meas, _hemi), summary in summaries.items():
        if meas != which_meas:
            continue

        _method, results = summary_results(summary)

        for term, result in results.items():
            # A model run without cluster correction reports no count at all.
            # Reading that as a zero would grey out every one of its terms,
            # leaving nothing to select, so skip it instead.
            if 'n_clusters' not in result:
                continue

            found[term] = found.get(term, 0) + result['n_clusters']

    return {term for term, total in found.items() if total == 0}


def _split_meas(parts, start):
    """Join parts[start:start+2] when they form one of the dotted measure names."""
    two = '.'.join(parts[start:start + 2])
    return two if two in SPECIAL_MEAS_NAMES else parts[start]


def split_model_path(model_path, resdir):
    """
    Name a verywise model from the directory holding it, as (group, model).

    The first folder under the results directory is the group the selector
    lists it under, and whatever is left is the model:

        results/agesqr                  -> ('agesqr', 'agesqr')
        results/main analysis/agesqr    -> ('main analysis', 'agesqr')
        results/a/b/c                   -> ('a', 'b/c')

    A model sitting directly in the results directory is its own group, which
    is what keeps `model_dir` able to rebuild the path from the pair.
    """
    relative = (os.path.basename(model_path) if model_path == resdir
                else os.path.relpath(model_path, resdir))

    if '/' in relative:
        return relative.split('/', 1)

    return relative, relative


def parse_verywise_filenames(d):
    """'lh.thickness.stack2.coef.mgh' -> ('lh', 'thickness')"""
    parts = d.split('.')
    return parts[0], _split_meas(parts, 1)


def parse_qdecr_filenames(d):
    """'lh.my_model.thickness' -> ('my_model', 'lh', 'thickness')"""
    parts = d.split('.')
    hemi, model = parts[0], parts[1]

    meas = _split_meas(parts, 2)
    if len(parts) > 3 and meas not in SPECIAL_MEAS_NAMES:
        raise ValueError(f'Incorrect (QDECR) project name. {parts}')

    return model, hemi, meas


def detect_models(resdir, results_format):
    """Walk `resdir` and describe every model found in it."""
    resdir = resolve_resdir(resdir)

    all_files = parse_directory_structure(resdir)
    if not all_files:
        raise ValueError('No .mgh files found in the specified directory.')

    rows = []
    for file_path in all_files:
        parent_dir = os.path.dirname(file_path)

        if results_format == 'verywise':
            group, model = split_model_path(parent_dir, resdir)
            hemi, meas = parse_verywise_filenames(os.path.basename(file_path))

        elif results_format == 'QDECR':  # TODO: adapt this to all QDECR formats
            model, hemi, meas = parse_qdecr_filenames(os.path.basename(parent_dir))
            group = os.path.dirname(parent_dir.replace(f'{resdir}/', ''))

        else:
            raise ValueError(f'Unknown results format: {results_format}')

        rows.append(dict(group=group, model=model, hemi=hemi, meas=meas))

    res = pd.DataFrame(rows).drop_duplicates()

    return {'results_directory': resdir,
            'results_format': results_format,
            'results': {group: data for group, data in res.groupby('group')},
            # Empty for QDECR, and for verywise runs older than 1.3
            'summaries': find_model_summaries(resdir, results_format)}


def has_groups(all_results):
    """
    Whether the results are organised in folders, or all in one.

    A model that sits directly in the results directory is its own group (see
    `split_model_path`), so when every group names a single model after itself
    there is no structure to show -- and the model selector should not invent
    one by grouping each model under its own heading.
    """
    return any(model != group
               for group, data in all_results['results'].items()
               for model in data.model.unique())


def model_dir(all_results, which_model, which_meas=None, hemi=None):
    """Directory holding the result files for one model (and hemisphere, for QDECR)."""
    resdir = all_results['results_directory']
    resformat = all_results['results_format']

    group, model = which_model.split('/', 1)

    if resformat == 'verywise':
        return f'{resdir}/{group}' if group == model else f'{resdir}/{group}/{model}'

    # QDECR keeps each hemisphere in its own directory. When no hemisphere is
    # requested, fall back to any hemisphere that was run for this model:
    # stack_names.txt is identical across them.
    if hemi is None:
        check_df = all_results['results'][group]
        hemi = check_df[check_df.model == model]['hemi'].unique()[0]
    else:
        hemi = f'{hemi[0]}h'

    return os.path.join(resdir, group, f'{hemi}.{model}.{which_meas}')


def detect_terms(all_results, which_model, which_meas):
    """Read the model's stack_names.txt -> {stack_number: stack_name}."""
    mdir = model_dir(all_results, which_model, which_meas)

    stacks = pd.read_table(os.path.join(mdir, 'stack_names.txt'), delimiter='\t')

    # The first stack is the intercept, which is never of interest here
    return dict(zip(list(stacks.stack_number)[1:], list(stacks.stack_name)[1:]))


# ===== FIT MAPS AS TERMS ======================================================
# Besides one coefficient map per term, newer verywise versions write the fit
# itself per vertex. These are selected like a term, but they are not
# coefficients: nothing is thresholded, and 0 is a real value rather than a
# vertex outside the cortex.

# Every fit statistic a run_vw_* function writes a map of, as
# {file suffix: label}. Which of them exist says which function was run:
#
#   run_vw_lm()       r2, r2adj, sigma, aic
#   run_vw_lmm()      singular, aic, r2c, r2m, and one ICC per grouping factor
#   run_vw_fastlmm()  lambda, icc, sigma2, tau2, aic
#
# The labels are verywise's own, so a map and the summary row describing it are
# named the same thing.
FIT_MAP_LABELS = {'aic': 'AIC',
                  # run_vw_lm(): a single-level linear model
                  'r2': 'R²',
                  'r2adj': 'Adjusted R²',
                  'sigma': 'Residual SD',
                  # run_vw_lmm(): fitted per vertex with lme4
                  'r2c': 'Conditional R²',
                  'r2m': 'Marginal R²',
                  'singular': 'Singular fit',
                  # run_vw_fastlmm(): one random intercept, in closed form
                  'lambda': 'Variance ratio λ',
                  'sigma2': 'Residual variance σ²',
                  'tau2': 'Random intercept variance τ²',
                  # The one ICC whose name does not vary, so it can be labelled
                  # from here. The numbered ones go through ICC_KEY_RE below,
                  # and are named after their grouping factor instead.
                  'icc': 'ICC'}

# ICC maps are the one family whose names are not fixed: run_vw_lmm() writes
# icc1, icc2, ... one per grouping factor, run_vw_fastlmm() a single `icc` for
# its only one.
ICC_KEY_RE = re.compile(r'^icc(?P<index>\d+)?$')

# The order the 'Model fit' group lists them in: the quantities that say how
# much the model explains, then the ones that say what is left over, then AIC.
FIT_MAP_ORDER = ('r2', 'r2adj', 'r2c', 'r2m', 'lambda', 'sigma', 'sigma2',
                 'tau2', 'singular', 'aic')


def is_fit_map(which_term):
    """Whether a term names a fit map rather than a model coefficient."""
    key = str(which_term)

    return key in FIT_MAP_LABELS or bool(ICC_KEY_RE.match(key))


def _icc_sort_key(stat):
    """icc, icc1, icc2, ... in that order; everything else first."""
    match = ICC_KEY_RE.match(stat)
    if match is None:
        return (0, 0)

    return (1, int(match.group('index') or 0))


def icc_factors(all_results, which_model, which_meas):
    """
    What each ICC map is the ICC *of*, as {map key: grouping factor}.

    icc1, icc2, ... follow the order the formula lists the grouping factors,
    which is the order the summary's own ICC block reports them in -- confirmed
    by their per-vertex medians matching the summary's. run_vw_fastlmm() has
    only one, which the summary names outright.

    Only the maps whose factor is known appear here, so a model with no summary
    (QDECR, or verywise before 1.3) yields nothing and its ICC maps stay
    numbered.
    """
    for (meas, _hemi), summary in model_summaries(all_results, which_model).items():
        if meas != which_meas:
            continue

        fit = summary.get('model_fit') or {}

        # run_vw_lmm(): {'ICC': {'idc': {min, median, max}, 'site': {...}}}.
        # Each value is checked for being a summary of its own, so that a
        # single ICC reported as {min, median, max} -- which is how
        # run_vw_fastlmm() writes its one -- cannot read as three grouping
        # factors named min, median and max.
        names = [name for name, stats in (fit.get('ICC') or {}).items()
                 if isinstance(stats, dict) and 'median' in stats]
        if names:
            return {f'icc{i}': name for i, name in enumerate(names, start=1)}

        # run_vw_fastlmm() names its single grouping factor in the summary head
        intercept = summary.get('random_intercept')
        if intercept:
            return {'icc': str(intercept)}

    return {}


def detect_fit_maps(all_results, which_model, which_meas):
    """
    The fit maps this model wrote, as {term key: label}, split into the
    random-effect ones and the rest.

    Returns (random_effects, model_fit), either of which may be empty.
    """
    if all_results['results_format'] != 'verywise':
        return {}, {}

    present = set()

    for hemi in HEMIS:
        hemi_dir = model_dir(all_results, which_model, which_meas, hemi=hemi)
        if not os.path.isdir(hemi_dir):
            continue

        prefix = f'{hemi[0]}h.{which_meas}.'
        for name in os.listdir(hemi_dir):
            if not (name.startswith(prefix) and name.endswith('.mgh')):
                continue

            stat = name[len(prefix):-len('.mgh')]
            if is_fit_map(stat):
                present.add(stat)

    factors = icc_factors(all_results, which_model, which_meas)

    random_effects = {}
    for stat in sorted(present, key=_icc_sort_key):
        match = ICC_KEY_RE.match(stat)
        if match is None:
            continue

        # Just the grouping factor: the group these sit under already says
        # they are ICCs. Where no summary names it, the map's own number
        # stands in -- and a lone unnumbered ICC has nothing to stand in for.
        random_effects[stat] = (factors.get(stat)
                                or match.group('index')
                                or 'ICC')

    model_fit = {stat: FIT_MAP_LABELS[stat] for stat in FIT_MAP_ORDER
                 if stat in present}

    return random_effects, model_fit


def term_groups(all_results, which_model, which_meas):
    """
    Everything that can be plotted for one model, grouped for the selector:
    its coefficients, then the random-effect maps, then the fit maps.
    """
    groups = {'Fixed effects': detect_terms(all_results, which_model, which_meas)}

    random_effects, model_fit = detect_fit_maps(all_results, which_model,
                                               which_meas)
    if random_effects:
        groups['Random effects (ICC)'] = random_effects
    if model_fit:
        groups['Model fit'] = model_fit

    return groups


# The cluster-wise corrections verywise can apply, as {method: the pattern its
# cluster map is named by}, in verywise's own canonical order.
#
# A cluster map carries the method that made it ('cache' for Monte Carlo, 'grf'
# for random field theory, 'tfce' for threshold-free cluster enhancement) and,
# for the first two, the threshold it was built at -- so these are patterns
# rather than names pinned to 'cache.th30.abs', which is only what the defaults
# happen to produce.
#
# One run can write several of these side by side, which is why each is kept
# separate: a vertex significant under Monte Carlo need not be under random
# field theory, so the app offers the choice instead of picking one.
CLUSTER_MAP_PATTERNS = {'mcz': 'cache.th*.sig.ocn.mgh',
                        'rft': 'grf.th*.sig.ocn.mgh',
                        'tfce': 'tfce.sig.ocn.mgh'}


def cluster_source(method):
    """The mask source naming one cluster-wise correction: 'mcz' -> 'cws_mcz'."""
    return f'cws_{method}'


def is_cluster_source(mask_source):
    """Whether a mask source is a cluster map, whichever correction made it."""
    return bool(mask_source) and str(mask_source).startswith('cws')


def cluster_source_method(mask_source):
    """
    Which correction a cluster mask source names: 'cws_mcz' -> 'mcz'.

    None for the bare 'cws', which stands for whichever the model happens to
    have, and for anything that is not a cluster map at all.
    """
    if not is_cluster_source(mask_source):
        return None

    _cws, _sep, method = str(mask_source).partition('_')

    return method or None


# What a beta map can be thresholded by, and the files each one needs: glob
# patterns, matched against the model's own directory and tried in order.
#
# Models run without cluster correction have no cluster map at all but may
# carry p or FDR maps instead; 'all' needs nothing beyond the coefficients.
MASK_PATTERNS = {
    # Whichever cluster map the model has, for the callers that only need
    # clusters and do not mind which correction produced them
    'cws': tuple(CLUSTER_MAP_PATTERNS.values()),
    **{cluster_source(method): (pattern,)
       for method, pattern in CLUSTER_MAP_PATTERNS.items()},
    'p': ('p.mgh',),
    'fdr': ('fdr.mgh',),
}


def _stem(all_results, which_meas, which_term, hemi):
    """The part of a result file's name before the kind of map it holds."""
    if all_results['results_format'] == 'QDECR':
        return f'stack{which_term}'

    return f'{hemi[0]}h.{which_meas}.stack{which_term}'


def _mask_path(mdir, stem, mask_source):
    """
    The file backing one threshold for one stack, or None if there is none.

    The patterns are tried in order, so 'cws' -- which stands for any cluster
    map -- resolves to the same correction `summary_results` describes.
    """
    for pattern in MASK_PATTERNS[mask_source]:
        # The directory and the stem are escaped, the pattern is not: a results
        # folder or a measure is free to contain a glob character, and only the
        # pattern is meant to be read as one
        found = sorted(glob.glob(os.path.join(glob.escape(mdir),
                                              f'{glob.escape(stem)}.{pattern}')))
        if found:
            return found[0]

    return None


def result_paths(all_results, which_model, which_term, which_meas, hemi,
                 mask_source='cws'):
    """
    Return the (mask map, coefficient map) paths for one hemisphere.

    The mask map is whichever file backs `mask_source`, None where the betas
    are shown unthresholded, and also None where `mask_source` asks for a map
    this model never wrote.
    """
    mdir = model_dir(all_results, which_model, which_meas, hemi=hemi)

    if is_fit_map(which_term):
        # A fit map is the whole file, and has nothing to threshold by
        return None, os.path.join(mdir, f'{hemi[0]}h.{which_meas}.'
                                        f'{which_term}.mgh')

    stem = _stem(all_results, which_meas, which_term, hemi)

    coef_path = os.path.join(mdir, f'{stem}.coef.mgh')

    if mask_source is None:
        return None, coef_path

    return _mask_path(mdir, stem, mask_source), coef_path


def available_masks(all_results, which_model, which_meas):
    """
    Which thresholds this model can actually offer, as a set.

    Read from the files on disk rather than from the summary: it is the
    presence of a map that decides whether an option can be drawn. Where a run
    applied more than one cluster-wise correction, every one of them is listed,
    so each can be offered in its own right. 'all' is always possible, so it is
    not listed.
    """
    present = set()

    for hemi in HEMIS:
        hemi_dir = model_dir(all_results, which_model, which_meas, hemi=hemi)
        if not os.path.isdir(hemi_dir):
            continue

        names = os.listdir(hemi_dir)
        for source, patterns in MASK_PATTERNS.items():
            if any(fnmatch.fnmatchcase(name, f'*.{pattern}')
                   for pattern in patterns for name in names):
                present.add(source)

    return present


def model_resolution(all_results, which_model, which_meas=None):
    """
    How many vertices this model was fitted on, or None when unknown.

    Taken from the summaries, so it costs no file reading. It is the ceiling
    for the display resolution: a coarser mesh can be drawn from a finer map,
    but not the other way round.
    """
    summaries = model_summaries(all_results, which_model)

    sizes = {summary.get('n_vertices') for (meas, _hemi), summary
             in summaries.items()
             if which_meas is None or meas == which_meas}

    sizes.discard(None)

    return min(sizes) if sizes else None


# ===== READ THE RESULTS =======================================================

def _load_mgh(path, dtype=np.float32):
    """Read an .mgh map as a flat, native-endian array (+/-Inf -> NaN)."""
    arr = np.asarray(nb.load(path).dataobj, dtype=dtype).ravel()
    if np.issubdtype(arr.dtype, np.floating):
        arr[~np.isfinite(arr)] = np.nan
    return arr


class VWResult(NamedTuple):
    """
    Vertex-wise result for one model / term / measure.

    Attributes
    ----------
    betas : dict
        hemi -> *all* observed beta values (nothing masked out).
    mask : dict
        hemi -> bool, True where the vertex belongs to a significant cluster.
    clusters : dict
        hemi -> cluster id per vertex, 0 where not significant. Ids are unique
        *across* hemispheres (the right hemisphere is offset by the number of
        left-hemisphere clusters) so that one colormap covers both.
    n_clusters : dict
        hemi -> number of significant clusters.
    """
    betas: dict
    mask: dict
    clusters: dict
    n_clusters: dict

    @property
    def sign_betas(self):
        """hemi -> beta values, NaN outside significant clusters."""
        return {h: np.where(self.mask[h], self.betas[h], np.nan) for h in HEMIS}

    @property
    def total_clusters(self):
        return int(sum(self.n_clusters.values()))

    @property
    def is_empty(self):
        return self.total_clusters == 0

    def beta_summary(self):
        """(min, mean, max) across all significant vertices of both hemispheres."""
        sign = np.concatenate([self.sign_betas[h] for h in HEMIS])
        if np.all(np.isnan(sign)):
            return np.nan, np.nan, np.nan
        return float(np.nanmin(sign)), float(np.nanmean(sign)), float(np.nanmax(sign))


def extract_results(all_results, which_model, which_term, which_meas,
                    mask_source='cws', alpha=None):
    """
    Read the maps for one model/term/measure.

    `mask_source` says what decides which vertices are shown: a cluster map
    ('cws_mcz', 'cws_rft', 'cws_tfce', or 'cws' for whichever the model has),
    'p' or 'fdr' a p-value map thresholded at `alpha`, or None every vertex
    that was fitted.

    Only a cluster map yields clusters; the others leave them empty, because a
    thresholded map has no cluster identity to speak of.
    """
    betas, mask, clusters, n_clusters = {}, {}, {}, {}

    # A fit map is never thresholded, whatever the display setting says
    if is_fit_map(which_term):
        mask_source, alpha = None, None

    missing_hemis = []
    cluster_offset = 0

    for hemi in HEMIS:
        mask_path, coef_path = result_paths(
            all_results, which_model, which_term, which_meas, hemi,
            mask_source=mask_source)

        # A mask was asked for but no file backs it: either the map is missing
        # or this model never wrote one, and both leave nothing to draw
        if not os.path.exists(coef_path) or (
                mask_source is not None
                and (mask_path is None or not os.path.exists(mask_path))):
            missing_hemis.append(hemi)
            continue

        beta = _load_mgh(coef_path)

        # Vertices outside the cortex come out as exact zeros in a
        # coefficient map. In a fit map zero is a real value -- an ICC of 0
        # means that factor holds none of the variance -- and the cortex
        # boundary is already non-finite, so leave those alone.
        # Treat them as
        # missing, so they neither colour the surface nor pile up at zero in
        # the density estimate. (Note: the cluster map's zeros are meaningful --
        # they mark non-significant vertices -- so only the betas are touched.)
        if not is_fit_map(which_term):
            beta[beta == 0.0] = np.nan

        betas[hemi] = beta

        if is_cluster_source(mask_source):
            sign_clusters = _load_mgh(mask_path, dtype=np.int32)

            mask[hemi] = sign_clusters > 0
            n_clusters[hemi] = int(sign_clusters.max())

            # Shift this hemisphere's ids so they do not collide with the other's
            clusters[hemi] = np.where(sign_clusters > 0,
                                      sign_clusters + cluster_offset, 0)
            cluster_offset += n_clusters[hemi]
        else:
            if mask_source is None:
                # Everything that was fitted. The betas are already NaN
                # outside the cortex, which keeps the medial wall uncoloured.
                keep = np.isfinite(beta)
            else:
                # Raw p values, with the medial wall sitting at 1.0, so the
                # threshold excludes it without any help
                keep = _load_mgh(mask_path) < alpha

            mask[hemi] = keep
            n_clusters[hemi] = 0
            clusters[hemi] = np.zeros_like(beta, dtype=np.int32)

    if missing_hemis:
        raise FileNotFoundError(
            f'Could not find result files for the {" nor the ".join(missing_hemis)} '
            'hemisphere. Please check your results directory for missing or '
            'corrupted files.')

    return VWResult(betas=betas, mask=mask, clusters=clusters, n_clusters=n_clusters)


# ===== SUMMARISE ==============================================================

def cluster_stats(result):
    """Per-cluster size and beta summaries, ordered left hemisphere first."""
    rows = []
    for hemi in HEMIS:
        if result.n_clusters[hemi] == 0:
            continue

        df = pd.DataFrame({'cluster': result.clusters[hemi],
                           'beta': result.betas[hemi]})
        df = df[df['cluster'] > 0]

        stats = df.groupby('cluster')['beta'].agg(['count', 'mean', 'min', 'max'])
        stats.columns = ['size', 'mean', 'min', 'max']
        stats.insert(0, 'hemi', hemi)

        rows.append(stats.reset_index())

    if not rows:
        return pd.DataFrame(columns=['cluster', 'hemi', 'size', 'mean', 'min', 'max'])

    out = pd.concat(rows, ignore_index=True)
    out['label'] = [f'Cluster {int(c)}' for c in out['cluster']]

    return out


def shared_vertices(result1, result2):
    """
    How many vertices two results have in common, per hemisphere.

    Models fitted on different meshes can still be compared, because the
    fsaverage meshes nest: the first 2,562 vertices of fsaverage *are*
    fsaverage4, in the same order. So the finer map is cut down to the length
    of the coarser one, which is the same thing the plotting engine does when
    a map is drawn on a coarser template.
    """
    return {hemi: min(len(result1.betas[hemi]), len(result2.betas[hemi]))
            for hemi in HEMIS}


def is_same_mesh(result1, result2):
    """Whether both results cover the same vertices, hemisphere by hemisphere."""
    return all(len(result1.betas[hemi]) == len(result2.betas[hemi])
               for hemi in HEMIS)


def compute_difference(result1, result2):
    """
    Subtract one result's beta map from the other, vertex by vertex.

    Nothing is masked: the difference is returned everywhere, including
    vertices that were significant in neither map. Vertices outside the cortex
    are NaN in both inputs (extract_results turns the exact zeros there into
    NaN), so they stay NaN here and render uncoloured -- that is why the medial
    wall still looks blank, not because it was masked out.

    Where the two were fitted on different meshes, both are cut to the vertices
    they share (see `shared_vertices`).
    """
    shared = shared_vertices(result1, result2)

    return {hemi: result1.betas[hemi][:shared[hemi]]
                  - result2.betas[hemi][:shared[hemi]]
            for hemi in HEMIS}


def compute_overlap(result1, result2):
    """
    Combine the significant clusters of two results.

    Returns (info, maps) where `maps` codes each vertex as
    1 = result1 only, 2 = result2 only, 3 = both,
    and `info` maps those same codes to [n_vertices, percentage].

    Results on different meshes are cut to the vertices they share.
    """
    maps, counts = {}, {}
    shared = shared_vertices(result1, result2)

    for hemi in HEMIS:
        # Note: build fresh arrays, never modify the inputs in place, and cut
        # both down to the vertices the two meshes share
        n = shared[hemi]
        maps[hemi] = (result1.mask[hemi][:n].astype(np.int8)
                      + 2 * result2.mask[hemi][:n].astype(np.int8))

        uniques, n = np.unique(maps[hemi], return_counts=True)
        counts[hemi] = {int(u): int(c) for u, c in zip(uniques, n) if u > 0}

    # Merge left and right
    info = {k: [counts['left'].get(k, 0) + counts['right'].get(k, 0)]
            for k in sorted(set(counts['left']) | set(counts['right']))}

    total = sum(v[0] for v in info.values())
    for v in info.values():
        v.append(round(v[0] / total * 100, 1) if total else 0.0)

    return info, maps
