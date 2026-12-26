"""Entities that become discoverable after platform setup."""

from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.toyota_na.entity_discovery import setup_entity_discovery


def test_adds_new_entities_once_and_unregisters_listener():
    config_entry, coordinator = Mock(), Mock()
    available, added = ["first"], []
    setup_entity_discovery(
        config_entry,
        coordinator,
        lambda entities, _: added.extend(entity.unique_id for entity in entities),
        lambda: [SimpleNamespace(unique_id=unique_id) for unique_id in available],
    )
    assert added == ["first"]

    [update] = coordinator.async_add_listener.call_args.args
    available += ["second", "second"]
    update()
    update()
    assert added == ["first", "second"]
    config_entry.async_on_unload.assert_called_once_with(
        coordinator.async_add_listener.return_value
    )
