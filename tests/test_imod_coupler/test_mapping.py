import numpy as np
import pytest
from imod import mf6, msw
from numpy.testing import assert_almost_equal, assert_array_equal
from primod.mapping.rch_svat_mapping import RechargeSvatMapping
from pytest_cases import parametrize_with_cases

from imod_coupler.drivers.ribametamod.utils import MemoryExchangePositiveFractions
from imod_coupler.logging.exchange_collector import ExchangeCollector
from imod_coupler.utils import create_mapping


@parametrize_with_cases(
    "src_idx,tgt_idx,nsrc,ntgt,operator,expected_map_dense,expected_mask",
    prefix="util_",
)
def test_create_mapping(
    src_idx, tgt_idx, nsrc, ntgt, operator, expected_map_dense, expected_mask
):
    """
    Test create_mapping function. Argument names are equivalent to those in the
    create_mapping function.
    """

    map_out, mask = create_mapping(src_idx, tgt_idx, nsrc, ntgt, operator)

    assert issubclass(map_out.dtype.type, np.floating)
    assert issubclass(mask.dtype.type, np.integer)

    assert map_out.shape == (ntgt, nsrc)
    assert map_out.nnz == len(src_idx)
    assert mask.shape == (ntgt,)

    assert_almost_equal(map_out.toarray(), expected_map_dense)
    assert_array_equal(mask, expected_mask)


def test_positive_fractions_exchange_does_not_mutate_source() -> None:
    source = np.array([-2.0, 3.0])
    source_before = source.copy()
    target = np.zeros(2)
    indices = np.array([0, 1], dtype=np.int32)
    coupling = MemoryExchangePositiveFractions(
        ptr_a=source,
        ptr_b=target,
        ptr_a_index=indices,
        ptr_b_index=indices,
        exchange_logger=ExchangeCollector(),
        label="positive_fractions",
        ptr_a_conversion=np.full(2, -1.0),
        exchange_operator="sum",
    )

    coupling.exchange()

    assert_array_equal(source, source_before)
    assert_array_equal(target, np.array([0.0, -3.0]))


@parametrize_with_cases("recharge", prefix="rch", has_tag="succeed")
def test_recharge_mapping(
    recharge: mf6.Recharge, prepared_msw_model: msw.MetaSwapModel
):
    """
    Test Recharge package validation
    """
    index, svat = prepared_msw_model["grid"].generate_index_array()

    rch_svat_mapping = RechargeSvatMapping(svat, recharge, index=index)

    assert np.all(rch_svat_mapping.dataset["layer"] == 1)
    assert np.all(rch_svat_mapping.dataset["svat"] == svat)
    assert rch_svat_mapping.dataset["rch_id"].max() == 12
    assert rch_svat_mapping.dataset["rch_active"].sum() == 12


@parametrize_with_cases("recharge", prefix="rch", has_tag="fail")
def test_recharge_mapping_fail(
    recharge: mf6.Recharge, prepared_msw_model: msw.MetaSwapModel
):
    index, svat = prepared_msw_model["grid"].generate_index_array()

    with pytest.raises(ValueError):
        RechargeSvatMapping(svat, recharge, index=index)
