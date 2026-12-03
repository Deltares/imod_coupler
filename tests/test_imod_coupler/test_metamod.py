import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import imod
import numpy as np
import pandas as pd
import pytest
import pytest_cases
import tomli
import tomli_w
from common_scripts.mf6_water_balance.combine import create_modflow_waterbalance_file
from imod.mf6 import open_cbc, open_hds
from imod.msw.fixed_format import VariableMetaData, format_fixed_width
from numpy.testing import assert_array_almost_equal
from primod.metamod import MetaMod
from pytest import FixtureRequest
from pytest_cases import parametrize_with_cases
from test_utilities import numeric_csvfiles_equal

from imod_coupler.drivers.metamod.utils import (
    CoupledPhreaticHeads,
    CoupledPhreaticRecharge,
    CoupledPhreaticStorage,
)
from imod_coupler.kernelwrappers.mf6_newton_wrapper import (
    PhreaticBCArray,
    PhreaticModelArray,
)
from imod_coupler.logging.exchange_collector import ExchangeCollector
from imod_coupler.utils import MemoryExchange

decimal_tolerance = 8


def dump_test(tmp_path_dev: Path, tmp_path_reg: Path):
    tmp_path_out = Path(str(tmp_path_reg).replace("reference_output", "test_output"))
    headfile_dev, cbcfile_dev, grbfile_dev, _ = mf6_output_files(tmp_path_dev)
    headfile_out, cbcfile_out, grbfile_out, _ = mf6_output_files(tmp_path_out)
    mf6_outdir = Path(os.path.dirname(headfile_out))
    mf6_outdir.mkdir(parents=True, exist_ok=True)
    shutil.copy(headfile_dev, str(headfile_out))
    shutil.copy(cbcfile_dev, str(cbcfile_out))
    shutil.copy(grbfile_dev, str(grbfile_out))


def mf6_output_files(path: Path) -> tuple[Path, Path, Path, Path]:
    """return paths to Modflow 6 output files"""
    path_mf6 = path / "Modflow6" / "GWF_1"

    return (
        path_mf6 / "GWF_1.hds",
        path_mf6 / "GWF_1.cbc",
        path_mf6 / "dis.dis.grb",
        path_mf6 / "GWF_1.lst",
    )


def msw_output_files(path: Path) -> Path:
    path_msw = path / "MetaSWAP"

    return path_msw / "msw" / "csv" / "tot_svat_per.csv"


def _write_dbot_svat_inp(tmp_path_dev, metamod_model):
    """FUTURE: Replace this logic when iMOd-python supports writing dbot input files"""
    _metadata_dict = {
        "svat": VariableMetaData(10, 1, 9999999, int),
        "bottom": VariableMetaData(10, -9999.0, 9999.0, float),
        "sc2": VariableMetaData(10, 0.0, 1.0, float),
    }
    _, svat = metamod_model.msw_model["grid"].generate_index_array()
    out = {}
    out["svat"] = svat.to_numpy()[svat.to_numpy() > 0]
    out["bottom"] = np.array([99.0] * out["svat"].size)
    index = metamod_model.coupling_list[0].mf6_max_layer.to_numpy()[0, 10:40].min()
    out["bottom"][10:40] = 5.0
    out["sc2"] = np.array([0.01] * out["svat"].size)

    with open(
        tmp_path_dev / metamod_model._metaswap_model_dir / "dbot_svat.inp", "w"
    ) as file:
        for row in pd.DataFrame(out).itertuples():
            for index, metadata in enumerate(_metadata_dict.values()):
                content = format_fixed_width(row[index + 1], metadata)
                file.write(content)
            file.write("\n")


def assert_sprinkling_fluxes(metaswap_dir, cbcfile, grbfile, model_case, metamod_model):
    """
    All assertion checks for sprinkling fluxes between MetaSWAP and MODFLOW 6.
    """
    has_sprinkling_grid = pytest_cases.matches_tag_query(
        model_case, has_tag="sprinkling_grid"
    )
    has_sprinkling_point = pytest_cases.matches_tag_query(
        model_case, has_tag="sprinkling_point"
    )
    msw_sprinkling_fluxes = imod.idf.open(metaswap_dir / "bdgPsgw" / "bdgPsgw*.idf")
    mf6_sprinking_fluxes = imod.mf6.open_cbc(cbcfile, grbfile)["wel_wells_msw"]
    # msw extraction in layer 1.
    msw_sprinkling_fluxes = msw_sprinkling_fluxes.sel(layer=1, drop=True).compute()
    # mf6 extraction in layer 3.
    # mf6 domain one column larger than msw domain, so drop first column
    mf6_sprinking_fluxes = (
        mf6_sprinking_fluxes.sel(layer=3, drop=True).drop_sel(x=100.0).compute()
    )
    # Test if selection resulted in right shape
    assert msw_sprinkling_fluxes.shape == mf6_sprinking_fluxes.shape
    # Test if fluxes abstracted from MODFLOW 6 are precipitated on MetaSWAP consistently.
    cell_area = imod.idf.open(metaswap_dir / "bdgPsgw" / "area*.idf").squeeze()
    msw_sprinkling_fluxes_m3 = msw_sprinkling_fluxes * cell_area * -1
    # Sum along the spatial dimensions (y and x) to compare fluxes as
    # timeseries.
    np.testing.assert_allclose(
        msw_sprinkling_fluxes_m3.sum(dim=["y", "x"]).data,
        mf6_sprinking_fluxes.sum(dim=["y", "x"]).data,
    )
    # Verify fluxes are nonzero
    assert msw_sprinkling_fluxes_m3.sum().to_numpy() < 0.0
    # Test the full spatial distribution of fluxes.
    if has_sprinkling_grid:
        np.testing.assert_allclose(
            msw_sprinkling_fluxes_m3.data, mf6_sprinking_fluxes.data
        )
    elif has_sprinkling_point:
        wel_ds = metamod_model.mf6_simulation["GWF_1"]["wells_msw"].dataset
        x_p = wel_ds["x"].item()
        y_p = wel_ds["y"].item()
        mf6_sprinking_fluxes_ts = mf6_sprinking_fluxes.sel(
            x=x_p, y=y_p, drop=True
        ).compute()
        np.testing.assert_allclose(
            msw_sprinkling_fluxes_m3.sum(dim=["y", "x"]).data,
            mf6_sprinking_fluxes_ts.data,
        )

    # Test if the unique values in the MODFLOW 6 sprinkling fluxes match the
    # expected values. We pump 8 m3/d from cells connected to one svat, and
    # 16 m3/d from cells connected to two svats.
    expected_unique_values = np.array([-16.0, -8.0, 0.0])
    unique_flux_values = np.unique(msw_sprinkling_fluxes_m3.values)
    np.testing.assert_array_almost_equal(
        unique_flux_values[~np.isnan(unique_flux_values)],
        expected_unique_values,
    )


def test_lookup_table_present(metaswap_lookup_table: Path) -> None:
    assert metaswap_lookup_table.is_dir()


def test_metaswap_dll_devel_present(modflow_dll_devel: Path) -> None:
    assert modflow_dll_devel.is_file()


def test_metaswap_dll_regression_present(modflow_dll_regression: Path) -> None:
    assert modflow_dll_regression.is_file()


def test_modflow_dll_devel_present(modflow_dll_devel: Path) -> None:
    assert modflow_dll_devel.is_file()


def test_modflow_dll_regression_present(modflow_dll_regression: Path) -> None:
    assert modflow_dll_regression.is_file()


@parametrize_with_cases("metamod_model", prefix="fail_write_")
def test_metamod_write_failure(
    tmp_path_dev: Path,
    metamod_model: MetaMod,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
) -> None:
    """
    Test if iMOD Python throws a error during writing coupled models that
    shouldn't work.
    """

    # FUTURE: This might change to ValidationError
    with pytest.raises(ValueError):
        metamod_model.write(
            tmp_path_dev,
            modflow6_dll=modflow_dll_devel,
            metaswap_dll=metaswap_dll_devel,
            metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
        )


@parametrize_with_cases("metamod_model", prefix="fail_run_")
def test_metamod_run_failure(
    tmp_path_dev: Path,
    metamod_model: MetaMod,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
) -> None:
    """
    Test if coupled models run failed with the iMOD Coupler development version.
    """

    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
        modflow6_write_kwargs={"validate": False},  # Turn off validation
    )

    with pytest.raises(subprocess.CalledProcessError):
        run_coupler_function(tmp_path_dev / metamod_model._toml_name)


@parametrize_with_cases("metamod_model")
def test_metamod_develop(
    tmp_path_dev: Path,
    metamod_model: MetaMod,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
    current_cases: dict[str, tuple[dict[str, Any], ...]],
) -> None:
    """
    Test if coupled models run with the iMOD Coupler development version.
    """
    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )

    dbot_active = metamod_model.mf6_simulation["GWF_1"].is_use_newton() & (
        "newton_pe" in str(tmp_path_dev)
    )
    if dbot_active:
        _write_dbot_svat_inp(tmp_path_dev, metamod_model)

    run_coupler_function(tmp_path_dev / metamod_model._toml_name)

    # Test if MetaSWAP output written
    metaswap_dir = tmp_path_dev / "metaswap"
    if dbot_active:
        assert len(list(metaswap_dir.glob("*/*.idf"))) == 2928  # longer runtime
    else:
        assert len(list(metaswap_dir.glob("*/*.idf"))) == 1704

    # Test if Modflow6 output written
    headfile, cbcfile, grbfile, _ = mf6_output_files(tmp_path_dev)

    assert headfile.exists()
    assert cbcfile.exists()
    # If computation failed, Modflow6 usually writes a headfile and cbcfile of 0
    # bytes.
    assert headfile.stat().st_size > 0
    assert cbcfile.stat().st_size > 0

    # Perform additional checks or setup for sprinkling cases
    model_case = current_cases["metamod_model"].func
    has_sprinkling = pytest_cases.matches_tag_query(model_case, has_tag="sprinkling")
    if has_sprinkling:
        assert_sprinkling_fluxes(
            metaswap_dir,
            cbcfile,
            grbfile,
            model_case,
            metamod_model,
        )


@parametrize_with_cases("metamod_model")
def test_metamod_regression(
    metamod_model: MetaMod,
    tmp_path_dev: Path,
    tmp_path_reg: Path,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    metaswap_dll_regression: Path,
    metaswap_dll_dep_dir_regression: Path,
    modflow_dll_regression: Path,
    run_coupler_function: Callable[[Path], None],
    imod_coupler_exec_regression: Path,
    request: FixtureRequest,
) -> None:
    """
    Regression test if coupled models run with the iMOD Coupler development and
    regression version. Test if results are near equal.
    """

    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )

    run_coupler_function(tmp_path_dev / metamod_model._toml_name)
    testname = re.sub(r"[\W]", "_", request.node.name)
    tmp_path_reg = Path(__file__).parent.parent / "reference_output" / testname

    # Read Modflow 6 output dev
    headfile_dev, cbcfile_dev, grbfile_dev, _ = mf6_output_files(tmp_path_dev)
    heads_dev = open_hds(headfile_dev, grbfile_dev)
    budgets_dev = open_cbc(cbcfile_dev, grbfile_dev)
    dump_test(tmp_path_dev, tmp_path_reg)

    # Read Modflow 6 output reg
    headfile_reg, cbcfile_reg, grbfile_reg, _ = mf6_output_files(tmp_path_reg)
    heads_reg = open_hds(headfile_reg, grbfile_reg)
    budgets_reg = open_cbc(cbcfile_reg, grbfile_reg)

    try:
        assert_array_almost_equal(
            heads_dev.compute(), heads_reg.compute(), decimal=decimal_tolerance
        )
    except AssertionError:
        sys.stderr.write(
            'Heads comparison failed. Check the output files in "tests/reference_output" for details.\n'
        )
        raise

    assert budgets_dev.keys() == budgets_reg.keys()

    for varname in budgets_dev.keys():
        try:
            assert_array_almost_equal(
                budgets_dev[varname].compute(),
                budgets_reg[varname].compute(),
                decimal=decimal_tolerance,
            )
        except AssertionError:
            sys.stderr.write(
                f'Budget comparison failed for variable "{varname}". Check the output files in "tests/reference_output" for details.\n'
            )
            raise


@parametrize_with_cases("metamod_model", glob="storage_coefficient_no_sprinkling")
def test_metamod_regression_balance_output(
    metamod_model: MetaMod,
    tmp_path_dev: Path,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
    reference_result_folder: Path,
) -> None:
    """
    compares the numerical output of the devel build with the expected results
    """
    # Write model again, but now with paths to devel dll
    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )

    run_coupler_function(tmp_path_dev / metamod_model._toml_name)

    _, _, _, mf6_lst_file = mf6_output_files(tmp_path_dev)
    msw_balance_results = msw_output_files(tmp_path_dev)

    # create modflow balance csv
    mf6_balance_output_file = tmp_path_dev / "waterbalance_output.csv"
    create_modflow_waterbalance_file(
        mf6_lst_file,
        output_file_csv=mf6_balance_output_file,
    )

    # define tolerance for modflow and metamod csv files, per column.
    eps = 1e-4
    mf6_tolerance_balance: dict[str, tuple[float, float]] = {
        "default": (2 * eps, 2 * eps),
        "RCH:RCH_MSW_IN": (
            3 * eps,
            3 * eps,
        ),  # this illustrates how to set different tolerances per column
    }
    msw_tolerance_balance: dict[str, tuple[float, float]] = {
        "default": (2 * eps, 2 * eps),
    }

    assert numeric_csvfiles_equal(
        mf6_balance_output_file,
        reference_result_folder
        / "test_metamod_regression_no_sprinkling_"
        / "waterbalance_output.csv",
        ";",
        mf6_tolerance_balance,
    )

    assert numeric_csvfiles_equal(
        msw_balance_results,
        reference_result_folder
        / "test_metamod_regression_no_sprinkling_"
        / "tot_svat_per.csv",
        ",",
        msw_tolerance_balance,
    )


@parametrize_with_cases("metamod_ss,metamod_sc", prefix="cases_metamod_")
def test_metamodel_storage_options(
    metamod_ss: MetaMod,
    metamod_sc: MetaMod,
    tmp_path: Path,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
) -> None:
    """
    Test and compare two coupled models with the Modflow 6 storage specified as
    storage coefficient and as specific storage. Test if results are near equal.
    """

    tmp_path_sc = tmp_path / "storage_coefficient"
    tmp_path_ss = tmp_path / "specific_storage"

    metamod_ss.write(
        tmp_path_ss,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )

    run_coupler_function(tmp_path_ss / metamod_ss._toml_name)

    # Read Modflow 6 output
    headfile_ss, cbcfile_ss, grbfile_ss, _ = mf6_output_files(tmp_path_ss)

    heads_ss = open_hds(headfile_ss, grbfile_ss)
    budgets_ss = open_cbc(cbcfile_ss, grbfile_ss)

    metamod_sc.write(
        tmp_path_sc,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )

    run_coupler_function(tmp_path_sc / metamod_sc._toml_name)

    # Read Modflow 6 output
    headfile_sc, cbcfile_sc, grbfile_sc, _ = mf6_output_files(tmp_path_sc)

    heads_sc = open_hds(headfile_sc, grbfile_sc)
    budgets_sc = open_cbc(cbcfile_sc, grbfile_sc)

    assert_array_almost_equal(
        heads_sc.compute(), heads_ss.compute(), decimal=decimal_tolerance
    )

    assert budgets_sc.keys() == budgets_ss.keys()

    for varname in budgets_sc.keys():
        assert_array_almost_equal(
            budgets_sc[varname].compute(),
            budgets_ss[varname].compute(),
            decimal=decimal_tolerance,
        )


@parametrize_with_cases("metamod_model", glob="storage_coefficient_no_sprinkling")
def test_metamod_exchange_logging(
    tmp_path_dev: Path,
    metamod_model: MetaMod,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
) -> None:
    """
    Test if logging works as intended
    """
    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )
    add_logging_request_to_toml_file(tmp_path_dev, metamod_model._toml_name)

    run_coupler_function(tmp_path_dev / metamod_model._toml_name)

    # Test if logging netcdf's  were written
    assert len(list((tmp_path_dev).glob("*.nc"))) == 2


@parametrize_with_cases("metamod_model", glob="storage_coefficient_no_sprinkling")
def test_metamod_solve_failure(
    tmp_path_dev: Path,
    metamod_model: MetaMod,
    metaswap_dll_devel: Path,
    metaswap_dll_dep_dir_devel: Path,
    modflow_dll_devel: Path,
    run_coupler_function: Callable[[Path], None],
) -> None:
    """
    Test if logging works as intended
    """
    # update solver settings; should not solve in 2 outer iterations
    metamod_model.mf6_simulation["solver"]["outer_maximum"] = 2
    metamod_model.mf6_simulation["solver"]["outer_dvclose"] = 0.000000001
    metamod_model.mf6_simulation["solver"]
    metamod_model.write(
        tmp_path_dev,
        modflow6_dll=modflow_dll_devel,
        metaswap_dll=metaswap_dll_devel,
        metaswap_dll_dependency=metaswap_dll_dep_dir_devel,
    )
    with pytest.raises(subprocess.CalledProcessError):
        run_coupler_function(tmp_path_dev / metamod_model._toml_name)
    # now set continue solve to true
    # imod-python does not support this yet, update mfsim.nam file manually
    mfsim_path = tmp_path_dev / metamod_model._modflow6_model_dir / "mfsim.nam"
    add_continue_to_mfsim_nam(mfsim_path)
    run_coupler_function(tmp_path_dev / metamod_model._toml_name)


def add_continue_to_mfsim_nam(mfsim_path: Path) -> None:
    """
    Read mfsim.nam and insert CONTINUE into the OPTIONS block.
    If no OPTIONS block exists, one is prepended at the top of the file.
    """
    content = mfsim_path.read_text()
    lines = content.splitlines(keepends=True)
    normalized_lines = [line.strip().upper() for line in lines]

    if "BEGIN OPTIONS" in normalized_lines:
        begin_idx = normalized_lines.index("BEGIN OPTIONS")
        try:
            end_idx = normalized_lines.index("END OPTIONS", begin_idx)
        except ValueError:
            end_idx = len(lines)
        block = normalized_lines[begin_idx + 1 : end_idx]

        if "CONTINUE" not in block:
            lines.insert(begin_idx + 1, "  CONTINUE\n")
    else:
        lines[0:0] = ["BEGIN OPTIONS\n", "  CONTINUE\n", "END OPTIONS\n"]

    mfsim_path.write_text("".join(lines))


def add_logging_request_to_toml_file(toml_dir: Path, toml_filename: str) -> None:
    """
    This function takes as input the path to a toml file written by MetaMod. It then adds a reference to an
    output config file to it, and creates the same output config file.
    """

    # add reference to output_config to metamod's toml file
    with open(toml_dir / toml_filename, "rb") as f:
        toml_dict = tomli.load(f)

    with open(toml_dir / toml_filename, "wb") as f:
        toml_dict["driver"]["coupling"][0]["output_config_file"] = (
            "./output_config.toml"
        )
        tomli_w.dump(toml_dict, f)

    # write output_config file
    output_config_content = textwrap.dedent(
        """\
    [general]
    output_dir = "{workdir}"

    [exchanges.storage]
    type = "netcdf"

    [exchanges.head]
    type = "netcdf"
    """
    )
    path_quadruple_backslash = "\\\\".join(
        (str(toml_dir)).split("\\")
    )  # on print ,"\\\\" gets rendered as "\\"
    with open(toml_dir / "output_config.toml", "w") as f:
        f.write(output_config_content.format(workdir=path_quadruple_backslash))


def test_newton_classes() -> None:
    nlay = 3
    nrow = 4
    ncol = 4
    idomain = np.ones((nlay, nrow, ncol))
    idomain[1, :, :] = -1  # layer two is inactive
    userid = (np.arange(nlay * nrow * ncol)).reshape((nlay, nrow, ncol))[idomain == 1]
    recharge = np.full((3 * 4), fill_value=0.001)
    recharge_nodelist = np.array(
        [1, 2, 3, 5, 6, 7, 9, 10, 11, 13, 14, 15]
    )  # layer 1, first 3 columns, one based MF6internal pointer
    saturation = np.ones_like(idomain)
    saturation[2, :, 2] = 0.5  # third column, phreatisch layer = 3
    saturation[0:2, :, 2] = 0.0
    saturation[0, :, 1] = 0.6  # second column, phreatisch layer = 1
    saturation[0, :, 0] = 1.0  # first column,  phreatisch layer = 1
    saturation = saturation[idomain == 1]
    phreatic_nodelist = (
        np.array(
            [
                1,
                2,
                35 - 16,
                5,
                6,
                39 - 16,
                9,
                10,
                43 - 16,
                13,
                14,
                47 - 16,
            ]
        )
        - 1
    )  # -16 for userid -> modelid since layer 2 is inactive
    max_layer = np.full(nrow * ncol, fill_value=nlay - 1)

    # recharge
    rch = PhreaticBCArray(
        (nlay, nrow, ncol),
        userid,
        saturation,
        recharge,
        recharge_nodelist,
        max_layer[recharge_nodelist - 1],
    )
    recharge_org = np.copy(recharge)
    rch.set_at_phreatic(recharge * 2)
    assert (recharge == recharge_org * 2).all()
    assert (recharge_nodelist - 1 == phreatic_nodelist).all()

    # storage
    sy = np.full(
        (nlay - 1, nrow, ncol), fill_value=0.15
    ).flatten()  # -1 to remove inactive second layer from internal array
    sy_org = np.copy(sy)
    ss = np.full(
        (nlay - 1, nrow, ncol), fill_value=0.1e-6
    ).flatten()  # -1 to remove inactive second layer from internal array
    ss_org = np.copy(ss)
    coupled_nodes = np.array([1, 2, 3, 5, 6, 7, 9, 10, 11, 13, 14, 15]) - 1
    # set storage pointers based on saturation

    sto_sy = PhreaticModelArray(
        (nlay, nrow, ncol),
        userid,
        saturation,
        sy,
        coupled_nodes,
        max_layer[coupled_nodes],
    )
    sto_ss = PhreaticModelArray(
        (nlay, nrow, ncol),
        userid,
        saturation,
        ss,
        coupled_nodes,
        max_layer[coupled_nodes],
    )

    new_sy = np.full((coupled_nodes.size), fill_value=0.20)
    # coupled first layer, first three columns
    # should only updates the phreatic nodes underlying the coupled nodes
    sto_sy.set_at_phreatic(new_sy)
    sto_ss.set_at_phreatic(np.zeros(coupled_nodes.size))
    phreatic_nodes = (
        np.array(
            [
                1,
                2,
                35 - 16,
                5,
                6,
                39 - 16,
                9,
                10,
                43 - 16,
                13,
                14,
                47 - 16,
            ]
        )
        - 1
    )  # -16 for userid -> modelid since layer 2 is inactive
    nodes = np.arange((nlay - 1) * nrow * ncol) + 1
    mask = np.ones_like(nodes)
    mask[phreatic_nodes - 1] = 0
    non_phreatic_nodes = nodes[mask.astype(dtype=bool)]
    # sets phreatic values for SY
    assert (sy[phreatic_nodes] == 0.2).all()
    assert (sy[non_phreatic_nodes] == 0.15).all()
    # zeros SS for phreatic nodes
    assert (ss[phreatic_nodes] == 0.0).all()
    assert (ss[non_phreatic_nodes] == 0.1e-6).all()
    # resets arrays to initial values
    sto_sy.reset()
    sto_ss.reset()
    assert (sy == sy_org).all()
    assert (ss == ss_org).all()

    # head
    heads = np.arange((nlay - 1) * nrow * ncol)
    hds = PhreaticModelArray(
        (nlay, nrow, ncol),
        userid,
        saturation,
        heads,
        coupled_nodes,
        max_layer[coupled_nodes],
    )
    phreatic_heads = hds.get_at_phreatic()
    assert (phreatic_heads == heads[phreatic_nodes]).all()


def test_coupled_newton_classes() -> None:
    nlay = 3
    nrow = 4
    ncol = 4
    idomain = np.ones((nlay, nrow, ncol))
    idomain[1, :, :] = -1  # layer two is inactive
    userid = (np.arange(nlay * nrow * ncol)).reshape((nlay, nrow, ncol))[idomain == 1]
    saturation = np.ones_like(idomain)
    saturation[2, :, 2] = 0.5  # third column, phreatisch layer = 3
    saturation[0:2, :, 2] = 0.0
    saturation[0, :, 1] = 0.6  # second column, phreatisch layer = 1
    saturation[0, :, 0] = 1.0  # first column,  phreatisch layer = 1
    saturation = saturation[idomain == 1]
    max_layer = np.full(nrow * ncol, fill_value=nlay - 1)

    # recharge
    recharge_mf6 = np.full((3 * 4), fill_value=0.001)
    recharge_msw = np.copy(recharge_mf6) * 2.0
    recharge_mf6_nodelist = np.array(
        [1, 2, 3, 5, 6, 7, 9, 10, 11, 13, 14, 15]
    )  # layer 1, first 3 columns, one based MF6internal pointer
    recharge_org = np.copy(recharge_mf6)
    phreatic_nodelist = [
        1,
        2,
        35 - 16,
        5,
        6,
        39 - 16,
        9,
        10,
        43 - 16,
        13,
        14,
        47 - 16,
    ]  # -16 for userid -> modelid since layer 2 is inactive
    rch = CoupledPhreaticRecharge(
        shape=(nlay, nrow, ncol),
        userid=userid,
        ptr_saturation=saturation,
        ptr_recharge=recharge_mf6,
        ptr_recharge_nodelist=recharge_mf6_nodelist,
        max_layer=max_layer[recharge_mf6_nodelist - 1],
        coupling=MemoryExchange(
            recharge_msw,
            recharge_mf6,
            np.arange(recharge_msw.size),
            np.arange(recharge_msw.size),
            ExchangeCollector(),
            "rch",
            exchange_operator="sum",
        ),
    )
    rch.exchange()
    assert (recharge_mf6 == recharge_org * 2).all()
    assert (recharge_mf6_nodelist == phreatic_nodelist).all()

    # storage
    sy_mf6 = np.full(
        (nlay - 1, nrow, ncol), fill_value=0.15
    ).flatten()  # -1 to remove inactive second layer from internal array
    sy_mf6_subset_top_layers = sy_mf6[: nrow * ncol]
    sy_msw = np.full((nrow, ncol), fill_value=0.2).flatten()
    sy_mf6_org = np.copy(sy_mf6)
    ss_mf6 = np.full(
        (nlay - 1, nrow, ncol), fill_value=0.1e-6
    ).flatten()  # -1 to remove inactive second layer from internal array
    ss_mf6_org = np.copy(ss_mf6)
    coupled_nodes = (
        np.array([1, 2, 3, 5, 6, 7, 9, 10, 11, 13, 14, 15]) - 1
    )  # zero based
    sto = CoupledPhreaticStorage(
        shape=(nlay, nrow, ncol),
        userid=userid,
        ptr_saturation=saturation,
        ptr_storage_sy=sy_mf6,
        ptr_storage_ss=ss_mf6,
        active_top_layer_nodes=coupled_nodes,
        max_layer=max_layer[coupled_nodes],
        coupling=MemoryExchange(
            sy_msw,
            sy_mf6_subset_top_layers[coupled_nodes],
            coupled_nodes,
            np.arange(coupled_nodes.size),
            ExchangeCollector(),
            "sy",
            exchange_operator="avg",
        ),
    )
    # evaluate exchange from msw pointer (values 0.2)
    sto.exchange()
    phreatic_nodes = (
        np.array(
            [
                1,
                2,
                35 - 16,
                5,
                6,
                39 - 16,
                9,
                10,
                43 - 16,
                13,
                14,
                47 - 16,
            ]
        )
        - 1  # zero based
    )  # -16 for userid -> modelid since layer 2 is inactive
    nodes = np.arange((nlay - 1) * nrow * ncol)
    mask = np.ones_like(nodes)
    mask[phreatic_nodes] = 0
    non_phreatic_nodes = nodes[mask.astype(dtype=bool)]
    # sets phreatic values for SY
    assert (sy_mf6[phreatic_nodes] == 0.2).all()
    assert (sy_mf6[non_phreatic_nodes] == 0.15).all()
    # zeros SS for phreatic nodes
    assert (ss_mf6[phreatic_nodes] == 0.0).all()
    assert (ss_mf6[non_phreatic_nodes] == 0.1e-6).all()
    # reset storage
    sto.sto_sy.reset()
    sto.sto_ss.reset()
    sy = sto.sto_sy.variable.reduced
    assert (sy == sy_mf6_org).all()
    assert (ss_mf6 == ss_mf6_org).all()

    # head
    heads_mf6 = np.arange((nlay - 1) * nrow * ncol)
    heads_msw = np.arange(nrow * ncol)
    hds = CoupledPhreaticHeads(
        shape=(nlay, nrow, ncol),
        userid=userid,
        ptr_saturation=saturation,
        ptr_heads=heads_mf6,
        active_top_layer_nodes=coupled_nodes,
        max_layer=max_layer[coupled_nodes],
        coupling=MemoryExchange(
            heads_mf6[coupled_nodes],
            heads_msw,
            np.arange(coupled_nodes.size),
            coupled_nodes,
            ExchangeCollector(),
            "heads",
            exchange_operator="avg",
        ),
    )
    hds.exchange()
    phreatic_heads = hds.coupling.ptr_b
    assert (phreatic_heads[coupled_nodes] == heads_mf6[phreatic_nodes]).all()
