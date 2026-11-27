from __future__ import annotations

import itertools
import os
import re
import shutil
import sys
import warnings
from pathlib import Path
from typing import Iterable, Literal, Sequence
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import anndata as ad
import numpy as np
import scipy.sparse as sp
import duckdb
import pandas as pd
import requests
import cellxgene_census
from appdirs import user_cache_dir
from tqdm import tqdm
from urllib3.util.retry import Retry

from requests.adapters import HTTPAdapter

REMOTE_URL = "https://object-store.rc.nectar.org.au/v1/AUTH_06d6e008e3e642da99d806ba3ea629c5"
ASSAY_URL = "{}/cellNexus-anndata".format(REMOTE_URL)
#METADATA_URL = "{}/cellNexus-metadata/cellnexus_metadata.2.3.0.parquet".format(REMOTE_URL)
SAMPLE_DATABASE_URL = "sample_hca2024_v2.4.0.parquet"
#CENSUS_METADATA_URL = "{}/cellNexus-metadata/census_cell_metadata.2.3.0.parquet".format(REMOTE_URL)
#CENSUS_SAMPLE_METADATA_URL = "{}/cellNexus-metadata/census_sample_metadata.2.3.0.parquet".format(REMOTE_URL)
MIN_EXPECTED_SIZE = 5000000

TIMEOUT = (10, 60)
MAX_ATTEMPTS = 5
CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_MAX_WORKERS = int(os.environ.get("CELLNEXUS_MAX_WORKERS", 8))
 
_thread_local = threading.local()

assay_map = {"counts": "counts", "cpm": "cpm", "sct": "sct"}

duckdb.DuckDBPyRelation.get_anndata = lambda self, **kwargs: get_anndata(self, **kwargs)
duckdb.DuckDBPyRelation.get_pseudobulk = lambda self, **kwargs: get_pseudobulk(self, **kwargs)

def _session() -> requests.Session:
    """One Session per thread (Session objects are not guaranteed thread-safe)."""
    s = getattr(_thread_local, "session", None)
    if s is None:
        retry = Retry(
            total=MAX_ATTEMPTS,
            backoff_factor=1.0,  # 1, 2, 4, 8 s ...
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        s = requests.Session()
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _thread_local.session = s
    return s
 
 
def is_h5_complete(path: Path) -> bool:
    """True if an HDF5/h5ad file opens cleanly (HDF5 rejects truncated files)."""
    try:
        import h5py
 
        with h5py.File(path, "r"):
            return True
    except Exception:
        return False
 
 
def download_file(url: str, dest: Path, progress: bool = True) -> Path:
    """Download ``url`` to ``dest`` atomically, with timeouts, retries and resume.
 
    Does nothing if ``dest`` already exists.
    """
    dest = Path(dest)
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
 
    last_err: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            offset = part.stat().st_size if part.exists() else 0
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            with _session().get(
                url, stream=True, allow_redirects=True, timeout=TIMEOUT, headers=headers
            ) as r:
                if r.status_code == 416:  # .part is already complete or invalid
                    part.unlink(missing_ok=True)
                    continue
                r.raise_for_status()
                if offset and r.status_code != 206:  # server ignored Range
                    offset = 0
                length = r.headers.get("Content-Length")
                expected = offset + int(length) if length is not None else None
 
                bar = tqdm(
                    total=expected, initial=offset, unit="B", unit_scale=True,
                    desc=dest.name, leave=False, disable=not progress,
                )
                with bar, part.open("ab" if offset else "wb") as fh:
                    for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                        fh.write(chunk)
                        bar.update(len(chunk))
 
            size = part.stat().st_size
            if expected is not None and size != expected:
                raise IOError(f"incomplete download: got {size} of {expected} bytes")
            os.replace(part, dest)  # atomic on the same filesystem
            return dest
        except (requests.RequestException, IOError) as e:
            last_err = e
            if attempt < MAX_ATTEMPTS:
                wait = 2 ** (attempt - 1)
                print(
                    f"cellNexusPy says: download of {dest.name} failed ({e}); "
                    f"retry {attempt}/{MAX_ATTEMPTS - 1} in {wait}s",
                    file=sys.stderr,
                )
                time.sleep(wait)
 
    raise RuntimeError(f"cellNexusPy says: failed to download {url}") from last_err
 
 
def download_many(
    jobs: Iterable[tuple[str, Path]],
    max_workers: int | None = None,
) -> list[Path]:
    """Download ``(url, dest)`` pairs concurrently. Returns dest paths in input order.
 
    All downloads are attempted; if any fail, a single error listing them is raised.
    """
    jobs = list(jobs)
    todo = [(u, Path(d)) for u, d in jobs if not Path(d).exists()]
    if todo:
        workers = max(1, min(max_workers or DEFAULT_MAX_WORKERS, len(todo)))
        print(
            f"cellNexusPy says: downloading {len(todo)} file(s) with {workers} worker(s)",
            file=sys.stderr,
        )
        errors: dict[Path, BaseException] = {}
        # Per-file byte bars are hidden when parallel; one bar counts files.
        per_file_bars = workers == 1
        with ThreadPoolExecutor(max_workers=workers) as pool, tqdm(
            total=len(todo), unit="file", desc="cellNexus"
        ) as bar:
            futures = {
                pool.submit(download_file, u, d, per_file_bars): d for u, d in todo
            }
            for fut in as_completed(futures):
                try:
                    fut.result()
                except BaseException as e:  # noqa: BLE001 - collect and report
                    errors[futures[fut]] = e
                bar.update(1)
        if errors:
            listing = "\n".join(f"  {p.name}: {e.__cause__ or e}" for p, e in errors.items())
            raise RuntimeError(
                f"cellNexusPy says: {len(errors)} of {len(todo)} download(s) failed; "
                f"re-run to resume them:\n{listing}"
            )
    return [Path(d) for _, d in jobs]

def is_parquet_valid(parquet_file):
    try:
        conn = duckdb.connect()
        conn.from_parquet(str(parquet_file))  # Try reading
        return True  # File is valid
    except Exception as e:
        print(f"Parquet file is corrupt: {e}")
        return False  # File is corrupt
        
def _get_default_cache_dir() -> Path:
    return Path(user_cache_dir("cellNexusPy"))

    # helper function to download file over http/https
def _sync_remote_file(full_url: str, output_file: Path):
    warnings.warn("_sync_remote_file is deprecated; use cellnexuspy.download.download_file",
                  DeprecationWarning, stacklevel=2)
    download_file(full_url, Path(output_file))
            
def get_metadata_url(filename: str) -> str:
    r""" Helper function to construct the full URL for a given metadata filename. This allows users to easily access different metadata files by providing just the filename.
    Args:
        filename (str): The name of the metadata file (e.g., "cellNexus_lr_signaling_pathway_strength_DEMO.parquet").
    Returns:
        str: The full URL for the metadata file.
    """

    filename = "hca2024_v2.4.0.parquet" if filename == "hca_2024" else "hca2025_v0.2.0.parquet" if filename == "hca_2025" else filename
    
    return "{}/cellNexus-metadata/{}".format(REMOTE_URL, filename)

def get_cell_communication_strength(
    cloud_metadata: str = "{}/cellNexus_lr_signaling_pathway_strength.parquet".format(REMOTE_URL),
    cache_dir: os.PathLike[str] = _get_default_cache_dir(),
) -> tuple[duckdb.DuckDBPyConnection, duckdb.DuckDBPyRelation]:
    r"""
    Downloads a parquet file with cell communication strength data into a cache folder. This file is automatically imported into DuckDB for filtering and manipulation.
    Args:
         cloud_metadata (str): The name of the cloud metadata to download.
         cache_dir (str): Path to the folder to locate the parquet file.
     Returns:
         A tuple containing a DuckDB connection and a DuckDB relation with the cell communication strength data.
     Example:
         >>> conn, metadata = get_cell_communication_strength(cloud_metadata=get_metadata_url("cellNexus_lr_signaling_pathway_strength_DEMO.parquet"))
         >>> metadata.filter("source_cell_type = 'T cell' AND target_cell_type = 'B cell'").fetchdf()
         source_cell_type target_cell_type signaling_pathway strength
    """
    return get_metadata(cloud_metadata=cloud_metadata, cache_dir=cache_dir)

# function to get metadata
def get_metadata(
    cloud_metadata: str = "hca_2024",
    cache_dir: os.PathLike[str] = _get_default_cache_dir(),
) -> tuple[duckdb.DuckDBPyConnection, duckdb.DuckDBPyRelation]:
    r""" Downloads a parquet file with the Human Cell Atlas metadata into a cache 
    folder. This file is automatically imported into DuckDB for filtering and manipulation.

    Args:
        cloud_metadata (str): The name of the cloud metadata to download.
        cache_dir (str): Path to the folder to locate the parquet file.
    Returns:
        A tuple containing a DuckDB connection and a DuckDB relation with the metadata.
    Example:
        >>> conn, metadata = get_metadata()
    """

    parquet_url = get_metadata_url(cloud_metadata)
    
    parquet_local = Path(cache_dir) / parquet_url.split("/")[-1]

    if not parquet_local.exists() or not is_parquet_valid(parquet_local):
        print("File is missing or corrupted. Re-downloading...")
        parquet_local.unlink(missing_ok=True)  # Delete the corrupted file
        download_file(parquet_url, parquet_local, progress=True)

    conn = duckdb.connect()
    return conn, conn.from_parquet(str(parquet_local))

def get_census_metadata(
    census_version: str = "2024-07-01"
) -> pd.DataFrame:
    r""" Retrieves human primary-data cell metadata from the CZ CELLxGENE Census.
    The result can be joined to the :func:`get_metadata` table via
    ``dataset_id`` and ``observation_joinid``.
    Args:
        census_version (str): The Census LTS version to query. It should match the
            version the cellNexus atlas was built from (``2024-07-01`` for ``hca_2024``).
    Returns:
        A pandas DataFrame with the Census cell metadata.
    Example:
        >>> conn, metadata = get_metadata()
        >>> census_metadata = get_census_metadata("2024-07-01")
        >>> metadata = metadata.join(conn.from_df(census_metadata), ["dataset_id", "observation_joinid"], how="left")
    """
    with cellxgene_census.open_soma(census_version=census_version) as census:

        cell_metadata = cellxgene_census.get_obs(
            census,
            "homo_sapiens",
            value_filter = "is_primary_data == True")

    return cell_metadata

def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'

def get_specific_annotation_columns(
    data: duckdb.DuckDBPyRelation | pd.DataFrame,
    col: str | Sequence[str],
    sample_n: int | None = None,
    include_query_columns: bool = True,
) -> list[str]:
    r"""Identify annotation columns functionally determined by key column(s).

    A non-key column ``x`` is kept when
    ``n_distinct(keys..., x) == n_distinct(keys...)``, i.e. ``x`` does not vary
    within each key combination. Useful for keeping sample- or
    pseudobulk-grain annotations and dropping cell-level columns.

    Works on both pandas DataFrames and lazy DuckDB relations from
    :func:`get_metadata` (DataFrames are wrapped in DuckDB).

    Args:
        data: A pandas DataFrame or DuckDB relation (e.g. from :func:`get_metadata`).
        col: Key column name(s), e.g. ``"sample_id"`` or
            ``["sample_id", "cell_type_unified_ensemble"]``.
        sample_n: Optional positive integer. If set, randomly sample this many
            rows before checking (DuckDB ``USING SAMPLE``). Faster but approximate.
        include_query_columns: If ``True``, include the key columns in the result.
            Default ``True``.

    Returns:
        Column names determined by ``col`` (optionally including the keys).

    Example:
        >>> conn, meta = get_metadata(parquet_url=SAMPLE_DATABASE_URL)
        >>> get_specific_annotation_columns(meta, "sample_id", sample_n=5000)
        >>> get_specific_annotation_columns(
        ...     meta, ["sample_id", "cell_type_unified_ensemble"], sample_n=5000
        ... )
    """
    keys = [col] if isinstance(col, str) else list(col)
    rel = duckdb.from_df(data) if isinstance(data, pd.DataFrame) else data
    if sample_n is not None:
        rel = rel.query("_s", f"SELECT * FROM _s USING SAMPLE {int(sample_n)} ROWS")

    key_sql = ", ".join(_quote_ident(k) for k in keys)
    others = [c for c in rel.columns if c not in keys]
    exprs = [f"count(DISTINCT ({key_sql})) AS n_key"] + [
        f"count(DISTINCT ({key_sql}, {_quote_ident(c)})) AS col_{i}"
        for i, c in enumerate(others)
    ]
    counts = rel.query("_t", f"SELECT {', '.join(exprs)} FROM _t").fetchone()

    specific = [c for i, c in enumerate(others) if counts[i + 1] == counts[0]]
    return (keys + specific) if include_query_columns else specific

def keep_quality_cells(
    table: duckdb.DuckDBPyRelation,
    empty_droplet_col: str = "empty_droplet",
    alive_col: str = "alive",
    doublet_col: str = "scDblFinder.class",
    nfeature_col: str = "feature_count",
    min_features: int = 5000
) -> duckdb.DuckDBPyRelation:
    r""" Filters the metadata table to keep only high-quality cells based on the specified columns for empty droplets, alive status, and doublet classification.
    Args:
        table (duckdb.DuckDBPyRelation): The metadata relation to filter.
        empty_droplet_col (str): The name of the column indicating whether a cell is an empty droplet.
        alive_col (str): The name of the column indicating whether a cell is alive.
        doublet_col (str): The name of the column indicating the doublet classification of a cell.
        nfeature_col (str): The name of the column indicating the number of features for a cell.
        min_features (int): The minimum number of features required for a cell to be considered high-quality.
    Returns:
        A DuckDB relation filtered to include only high-quality cells that are not empty droplets, are alive, and are not classified as doublets.
    Example:
        >>> conn, metadata = get_metadata()
        >>> filtered_metadata = keep_quality_cells(metadata)
    """
    table = table.filter(f"""
                         "{empty_droplet_col}" == false AND
                         "{alive_col}" == true AND
                         "{doublet_col}" != 'doublet' AND
                         "{nfeature_col}" >= '{min_features}'
                        """)
    
    return table

def sync_assay_files(
    url: str = ASSAY_URL,
    cache_dir: Path = _get_default_cache_dir(),
    subdir: str = "",
    atlas: str = "",
    cell_aggregation: str = "",
    files: Iterable[str] = [],
    max_workers: int | None = None,
):
    jobs = _assay_jobs(url, cache_dir, atlas, cell_aggregation, subdir, files)
    for path in download_many(jobs, max_workers=max_workers):
        yield subdir, path

def _assay_jobs(url, cache_dir, atlas, cell_aggregation, subdir, files):
    jobs = []
    for file in files:
        if cell_aggregation == "single_cell":
            sub_url = f"{url}/{atlas}/{subdir}/{file}"
        else:
            sub_url = f"{url}/{atlas}/{cell_aggregation}/{subdir}/{file}"
        path = Path(cache_dir) / atlas / cell_aggregation / subdir / file
        if path.exists() and not is_h5_complete(path):
            print(f"cellNexusPy says: {path.name} is incomplete; re-downloading", file=sys.stderr)
            path.unlink()
        jobs.append((sub_url, path))
    return jobs
        
def filter_pseudobulk(file, data, coldata_columns):
    cells = data.filter("file_id_cellNexus_pseudobulk ="  + "'"+str(file).split("/")[-1]+"'").fetchdf()
    cell_ids = cells["sample_id"].astype(str) + "___" + cells["cell_type_unified_ensemble"].astype(str)
    anndata = ad.read_h5ad(file)
    ann = anndata[cell_ids.unique()].copy()

    # Use the precomputed column set from the full query (identical for every
    # file) so concatenated obs share one schema. Per-file FD detection can
    # disagree across files and break concatenation.
    if coldata_columns is None:
        raise ValueError(
            "Internal error: `coldata_columns` is required for pseudobulk. "
            "Compute it once via `get_specific_annotation_columns` before fetching."
        )
    subdata = cells.loc[:, coldata_columns].drop_duplicates().copy()
    subdata.index = (
        subdata["sample_id"].astype(str)
        + "___"
        + subdata["cell_type_unified_ensemble"].astype(str)
    )

    ann.obs = subdata.reindex(ann.obs.index)
    return ann

def filter_metacell(file, data):
    df = data.filter("file_id_cellNexus_single_cell ="  + "'"+str(file).split("/")[-1]+"'").fetchdf()
    df["file_id_cellNexus_metacell"] = df["file_id_cellNexus_single_cell"].astype(str)
    filt_ad = ad.read_h5ad(file)
    
    columns = ["sample_id","metacell_2","metacell_id","dataset_id", "assay", "assay_ontology_term_id", 
        "development_stage", "development_stage_ontology_term_id", "disease", "disease_ontology_term_id", 
        "donor_id", "experiment___", "explorer_url", "feature_count", "is_primary_data", 
        "organism", "organism_ontology_term_id", "published_at", "raw_data_location", 
        "revised_at", "sample_heuristic", "schema_version", "self_reported_ethnicity", 
        "self_reported_ethnicity_ontology_term_id", "sex", "sex_ontology_term_id", "tissue", 
        "tissue_ontology_term_id", "tissue_type", "title", "tombstone", "url", "age_days", 
        "tissue_groups", "atlas_id", "sample_chunk", "file_id_cellNexus_single_cell", 
        "file_id_cellNexus_metacell", "dir_prefix"]
    filt_ad.obs = filt_ad.obs[[c for c in columns if c in filt_ad.obs.columns]].drop_duplicates()

    return filt_ad


def filter_single_cell(file, data):
    cells = data.filter("file_id_cellNexus_single_cell ="  + "'"+str(file).split("/")[-1]+"'").fetchdf()
    cells["cell_id"] = cells["cell_id"].astype(int).astype(str)
    anndata = ad.read_h5ad(file)
    anndata.obs.index = anndata.obs.index.astype(str)
    cells = cells[cells["cell_id"].isin(anndata.obs.index)]
    cell_ids = cells["cell_id"].astype(int).astype(str)

    anndata = anndata[cell_ids].copy()
    anndata.obs = cells
    anndata.obs.index = anndata.obs["cell_id"]

    return anndata
    
def _anndata_constructor(
    data: duckdb.DuckDBPyRelation | pd.DataFrame,
    assays: str = "counts",
    cell_aggregation: str = "single_cell",
    cache_directory: Path = _get_default_cache_dir(),
    features: Iterable = slice(None, None, None),
    max_workers: int | None = None
) -> ad.AnnData:
    
    # error checking
    assays_list = [assays] if isinstance(assays, str) else assays
    assert all(a in assay_map for a in assays_list), f"assays must be one or more of {list(assay_map.keys())}"
    assert isinstance(cache_directory, Path), "cache_directory must be a Path"
    
    if isinstance(data, pd.DataFrame):
        data = duckdb.from_df(data)
    
    cache_directory.mkdir(exist_ok=True, parents=True)

    if cell_aggregation != "single_cell" and cell_aggregation != "pseudobulk": data = data.filter(cell_aggregation + " IS NOT NULL")
    
    if cell_aggregation == "pseudobulk":
        # Pseudobulk files are computed from quality-controlled cells only
        if all(c in data.columns for c in ["empty_droplet", "alive", "scDblFinder.class"]):
            data = keep_quality_cells(data)
        files_to_read = (
            data.project("file_id_cellNexus_pseudobulk").distinct().fetchdf()["file_id_cellNexus_pseudobulk"]
        )
        # Compute once on the full query so every file-level AnnData shares
        # identical obs columns before concatenation; per-file detection can
        # disagree.
        pseudobulk_coldata_columns = get_specific_annotation_columns(
            data,
            ["sample_id", "cell_type_unified_ensemble"],
            sample_n=100_000,
            include_query_columns=True,
        )
    else:
        files_to_read = (
            data.project("file_id_cellNexus_single_cell").distinct().fetchdf()["file_id_cellNexus_single_cell"]
        )
    
    atlas = data.project('"atlas_id"').distinct().fetchdf()["atlas_id"][0]                                                                                                                      
    
    features = _normalise_features(features)

    jobs_by_assay = {
    a: _assay_jobs(ASSAY_URL, cache_directory, atlas, cell_aggregation, a, files_to_read)
        for a in assays_list
    }
    # One parallel batch across all assays (counts + cpm + sct overlap)
    download_many([j for jobs in jobs_by_assay.values() for j in jobs], max_workers=max_workers)

    if cell_aggregation == "pseudobulk":
        read = lambda f: filter_pseudobulk(f, data, pseudobulk_coldata_columns)
    elif cell_aggregation == "metacell_2":
        read = lambda f: filter_metacell(f, data)
    else:
        read = lambda f: filter_single_cell(f, data)

    result = None
    keep_idx = None
    for assay in assays_list:
        ads = [read(path) for _, path in jobs_by_assay[assay]]
        # Decide which files to keep from the first assay and reuse that
        # selection for the others, so every layer has the same observations
        if keep_idx is None:
            keep_idx = _files_with_features(ads, features)
        ads = _align_features([ads[i] for i in keep_idx], features)

        concatenated = ad.concat(ads, index_unique=None if cell_aggregation == "pseudobulk" else "_")

        if result is None:
            result = concatenated
            result.layers[assay] = result.X.copy()
            result.X = None
        else:
            result.layers[assay] = concatenated[result.obs_names, result.var_names].X.copy()

    return result


def _normalise_features(features) -> list[str] | None:
    """Return requested features as a list, or None when all genes are wanted."""
    if features is None or isinstance(features, slice):
        return None
    if isinstance(features, str):
        return [features]
    return list(features)


def _files_with_features(ads: list[ad.AnnData], features: list[str] | None) -> list[int]:
    """Indices of the AnnData objects that contain every requested feature.

    Mirrors cellNexus R: experiments missing any requested feature are dropped.
    """
    if features is None:
        return list(range(len(ads)))

    keep_idx = [i for i, a in enumerate(ads) if a.var_names.isin(features).sum() == len(set(features))]
    dropped_count = len(ads) - len(keep_idx)
    if not keep_idx:
        raise ValueError(
            "cellNexusPy says: None of the experiments contain all requested features. "
            "Please select different features."
        )
    if dropped_count > 0:
        warnings.warn(
            f"cellNexusPy says: {dropped_count} experiment(s) were dropped because "
            "they did not contain all requested features."
        )
    return keep_idx


def _align_features(ads: list[ad.AnnData], features: list[str] | None) -> list[ad.AnnData]:
    """Subset every AnnData to the same genes before concatenation.

    With ``features`` the requested order is preserved; otherwise the genes
    shared by all objects are used (intersection), as in cellNexus R.
    """
    if features is not None:
        return [a[:, features] for a in ads]

    common_genes = ads[0].var_names
    for a in ads[1:]:
        common_genes = common_genes.intersection(a.var_names, sort=False)
    if any(a.n_vars != len(common_genes) for a in ads):
        warnings.warn(
            "cellNexusPy says: Not all genes completely overlap across the provided objects. "
            "Counts are generated by genes intersection."
        )
    return [a[:, common_genes] for a in ads]

def get_anndata(
    data: duckdb.DuckDBPyRelation | pd.DataFrame,
    assays: Literal["counts", "cpm", "sct"] = "counts",
    cache_directory: Path = _get_default_cache_dir(),
    features: Iterable = slice(None, None, None)
):
    r""" Main function to get the :obj:`AnnData` object with the single cell data and the metadata.

    Args:
        data (duckdb.DuckDBPyRelation | pd.DataFrame): Metadata filtered with information of experiments of interest.
        assays (str): Type of gene expression data `counts` (raw), `cpm` (normalized), or `sct` (sctransform normalized).
        cache_directory (str): Path to the folder to locate the parquet file.
        features (Iterable): List of Ensembl ids to subset the :obj:`AnnData` object to the
                             specific genes of interest.
    Returns:
        An :obj:`AnnData` object containing the single cell data and the metadata.
    Example:
        >>> conn, metadata = get_metadata()
        >>> filtered_metadata = keep_quality_cells(metadata)
        >>> adata = get_anndata(filtered_metadata, assays="cpm", features=['ENSG00000134644'])
    """
    return _anndata_constructor(data, assays=assays, cell_aggregation="single_cell", cache_directory=_get_default_cache_dir(), features=features)

def get_pseudobulk(
    data: duckdb.DuckDBPyRelation | pd.DataFrame,
    assays: Literal["counts", "cpm", "sct"] = "counts",
    cache_directory: Path = _get_default_cache_dir(),
    features: Iterable = slice(None, None, None)
):
    r""" Main function to get the :obj:`AnnData` object with the pseudobulk data and the metadata.

    Args:
        data (duckdb.DuckDBPyRelation | pd.DataFrame): Metadata filtered with information of experiments of interest.
        assays (str): Type of gene expression data `counts` (raw), `cpm` (normalized), or `sct` (sctransform normalized).
        cache_directory (str): Path to the folder to locate the parquet file.
        features (Iterable): List of Ensembl ids to subset the :obj:`AnnData` object to the
                             specific genes of interest.
    Returns:
        An :obj:`AnnData` object containing the pseudobulk data and the metadata.
    Example:
        >>> conn, metadata = get_metadata()
        >>> filtered_metadata = keep_quality_cells(metadata)
        >>> pseudobulk_adata = get_pseudobulk(filtered_metadata, assays="cpm", features=['ENSG00000134644'])
    """
    return _anndata_constructor(data, assays=assays, cell_aggregation="pseudobulk", cache_directory=_get_default_cache_dir(), features=features)

"""
def get_metacell(
    data: duckdb.DuckDBPyRelation,
    cell_aggregation: str = "metacell_2",
    assays: Literal["counts", "cpm"] = "counts",
    cache_directory: Path = _get_default_cache_dir(),
    features: Iterable = slice(None, None, None)
):
    r Main function to get the :obj:`AnnData` object with the metacell data and the metadata.

    Args:
        data (duckdb.DuckDBPyRelation | pd.DataFrame): Metadata filtered with information of experiments of interest.
        assays (str): Type of gene expression data `counts` (raw) or `cpm` (normalized).
        cell_aggregation (str): Type of cell aggregation to be used: `pseudobulk` or `metacell`.
        cache_directory (str): Path to the folder to locate the parquet file.
        features (Iterable): List of Ensembl ids to subset the :obj:`AnnData` object to the
                             specific genes of interest.
    
    return _get_anndata(data, assays=assays, cell_aggregation=cell_aggregation, cache_directory=cache_directory, features=features)
"""