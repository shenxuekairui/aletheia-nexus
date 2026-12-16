"""Figure ownership and warnings about raster content in tables."""

from dataclasses import replace

import pytest

from aletheia_nexus.content.models import PageLayout, PageObject
from aletheia_nexus.content.parser import _objects, _table_raster_warnings


def associate(caption_boxes, image_boxes, reverse=False):
    blocks = [
        dict(
            id=f"c{i}",
            anchor_id=f"a{i}",
            page=1,
            kind="caption",
            text=f"Fig. {i + 1}. Example.",
        )
        for i in range(len(caption_boxes))
    ]
    anchors = [dict(id=f"a{i}", bbox=box) for i, box in enumerate(caption_boxes)]
    images = [
        PageObject("image", f"im{i}", 300, 200, box)
        for i, box in enumerate(image_boxes)
    ]
    if reverse:
        blocks.reverse()
        images.reverse()
    figures, _, unassociated = _objects(
        blocks, anchors, {1: PageLayout(1, 600, 800, objects=tuple(images))}
    )
    return {
        f["caption_block_id"]: {o["name"] for o in f["source_objects"]} for f in figures
    }, unassociated


@pytest.mark.parametrize("reverse", [False, True])
def test_true_two_sided_ambiguity_keeps_caption_only(reverse):
    groups, unassociated = associate(
        [(0.1, 0.48, 0.8, 0.5)],
        [(0.1, 0.52, 0.8, 0.7), (0.1, 0.28, 0.8, 0.46)],
        reverse,
    )
    assert groups == {"c0": set()}
    assert unassociated == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_same_side_shared_group_has_no_first_caption_winner(reverse):
    groups, unassociated = associate(
        [(0.1, 0.35, 0.8, 0.37), (0.1, 0.38, 0.8, 0.4)],
        [(0.1, 0.42, 0.8, 0.6)],
        reverse,
    )
    assert groups == {"c0": set(), "c1": set()}
    assert unassociated == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_partial_ownership_does_not_trim_a_candidate_or_choose_its_other_side(reverse):
    groups, unassociated = associate(
        [(0.1, 0.5, 0.85, 0.52), (0.1, 0.67, 0.35, 0.69)],
        [(0.1, 0.55, 0.35, 0.65), (0.55, 0.55, 0.85, 0.65), (0.1, 0.37, 0.85, 0.47)],
        reverse,
    )
    assert groups == {"c0": set(), "c1": {"im0"}}
    assert unassociated == 2


def test_far_opposite_side_does_not_expand_original_seed_window():
    groups, _ = associate(
        [(0.1, 0.4, 0.8, 0.42)],
        [(0.1, 0.43, 0.8, 0.6), (0.1, 0.2, 0.8, 0.3)],
    )
    assert groups == {"c0": {"im0"}}


def test_image_overlapping_caption_remains_unassigned():
    groups, unassociated = associate([(0.1, 0.4, 0.8, 0.42)], [(0.1, 0.3, 0.8, 0.6)])
    assert groups == {"c0": set()}
    assert unassociated == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_side_by_side_figures_keep_separate_groups(reverse):
    groups, unassociated = associate(
        [(0.1, 0.4, 0.4, 0.42), (0.55, 0.4, 0.85, 0.42)],
        [(0.1, 0.44, 0.4, 0.7), (0.55, 0.44, 0.85, 0.7)],
        reverse,
    )
    assert groups == {"c0": {"im0"}, "c1": {"im1"}}
    assert unassociated == 0


def _table_with_image():
    anchors = {
        "caption": dict(page=1, bbox=[0.1, 0.7, 0.9, 0.75]),
        "left": dict(page=1, bbox=[0.1, 0.1, 0.3, 0.3]),
        "right": dict(page=1, bbox=[0.6, 0.1, 0.9, 0.3]),
    }
    table = dict(
        id="t1",
        anchor_id="caption",
        caption_block_id="caption",
        cells=[dict(anchor_id="left"), dict(anchor_id="right")],
    )
    image = PageObject("image", "conditions", 100, 100, (0.2, 0.4, 0.8, 0.6))
    layout = PageLayout(page=1, width=600, height=800, lines=(), objects=(image,))
    return table, anchors, layout


def test_actual_table_image_has_its_own_bounded_notice():
    table, anchors, layout = _table_with_image()
    (warning,) = _table_raster_warnings(table, [], anchors, layout, set())
    assert warning["regions"] == [[0.2, 0.4, 0.8, 0.6]]
    assert warning["object_id"] == "t1" and warning["page"] == 1
    assert warning["code"] == "RASTER_REGION_TEXT_UNVERIFIED"
    assert "conditions or results" in warning["detail"]
    assert table["cells"] == [dict(anchor_id="left"), dict(anchor_id="right")]


def test_caption_extent_includes_diagram_wider_than_its_cell_text():
    table, anchors, layout = _table_with_image()
    anchors["right"]["bbox"][2] = 0.7
    (warning,) = _table_raster_warnings(table, [], anchors, layout, set())
    assert warning["regions"] == [[0.2, 0.4, 0.8, 0.6]]


@pytest.mark.parametrize(
    "box",
    [
        (0.2, 0.8, 0.8, 0.9),  # Above the table caption.
        (0.2, 0.01, 0.8, 0.09),  # Below the observed grid.
        (0.91, 0.4, 0.99, 0.6),  # Another column.
        (0.2, 0.4, 0.21, 0.41),  # Small decoration.
    ],
)
def test_unrelated_images_do_not_warn_the_table(box):
    table, anchors, layout = _table_with_image()
    layout = replace(layout, objects=(replace(layout.objects[0], bbox=box),))
    assert not _table_raster_warnings(table, [], anchors, layout, set())


def test_intervening_caption_or_existing_figure_notice_prevents_borrowing():
    table, anchors, layout = _table_with_image()
    anchors["other"] = dict(page=1, bbox=[0.1, 0.35, 0.8, 0.38])
    block = dict(id="other", anchor_id="other", page=1, kind="caption")
    assert not _table_raster_warnings(table, [block], anchors, layout, set())
    assert not _table_raster_warnings(table, [], anchors, layout, {(1, "conditions")})
    assert not _table_raster_warnings(
        {**table, "cells": []}, [], anchors, layout, set()
    )


def test_tiled_image_keeps_its_observed_extent_and_other_page_is_not_borrowed():
    table, anchors, layout = _table_with_image()
    first = replace(layout.objects[0], bbox=(0.2, 0.4, 0.8, 0.5))
    second = replace(first, name="conditions2", bbox=(0.2, 0.5, 0.8, 0.6))
    layout = replace(layout, objects=(first, second))
    (warning,) = _table_raster_warnings(table, [], anchors, layout, set())
    assert warning["regions"] == [[0.2, 0.4, 0.8, 0.6]]
    anchors["left"]["page"] = anchors["right"]["page"] = 2
    assert not _table_raster_warnings(table, [], anchors, layout, set())
