"""Typed game state models and public-information firewall for auto-balatro."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


RANK_ORDER: dict[str, int] = {
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "T": 10,
    "10": 10,
    "J": 11,
    "Q": 12,
    "K": 13,
    "A": 14,
}

NOMINAL_CHIPS: dict[str, int] = {
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "T": 10,
    "10": 10,
    "J": 10,
    "Q": 10,
    "K": 10,
    "A": 11,
}

SUIT_SYMBOLS: dict[str, str] = {
    "H": "♥",
    "D": "♦",
    "C": "♣",
    "S": "♠",
}


class CardModel(BaseModel):
    index: int = 0
    id: int = 0
    key: str = ""
    card_key: str | None = None
    set: str = "Default"
    name: str = ""
    internal_name: str = ""
    suit: str | None = None
    suit_name: str | None = None
    rank: str | None = None
    rank_name: str | None = None
    rank_id: int | None = None
    nominal: int | None = None
    enhancement: str | None = None
    edition: str | None = None
    seal: str | None = None
    rarity: int | None = None
    blueprint_compat: bool = True
    hidden: bool = False
    debuff: bool = False
    highlighted: bool = False
    forced_selection: bool = False
    eternal: bool = False
    perishable: bool = False
    perish_tally: int | None = None
    rental: bool = False
    cost: int = 0
    sell_cost: int = 0
    ability: dict[str, Any] = Field(default_factory=dict)
    effect_text: str = ""

    @property
    def is_stone(self) -> bool:
        return self.enhancement == "m_stone" or self.ability.get("effect") == "Stone Card"

    @property
    def is_wild(self) -> bool:
        return (not self.debuff) and (
            self.enhancement == "m_wild" or self.ability.get("effect") == "Wild Card"
        )

    def effective_rank_id(self) -> int:
        if self.hidden or self.is_stone:
            return 0
        if self.rank_id:
            return int(self.rank_id)
        if self.rank and self.rank in RANK_ORDER:
            return RANK_ORDER[self.rank]
        return 0

    def effective_nominal(self) -> int:
        if self.debuff or self.hidden:
            return 0
        if self.is_stone:
            return 0
        if self.nominal is not None:
            return int(self.nominal)
        if self.rank and self.rank in NOMINAL_CHIPS:
            return NOMINAL_CHIPS[self.rank]
        return 0

    def is_face(self, pareidolia: bool = False) -> bool:
        if self.hidden or self.is_stone:
            return False
        if pareidolia:
            return True
        return self.effective_rank_id() in (11, 12, 13)

    def matches_suit(self, target_suit: str, smeared: bool = False) -> bool:
        if self.hidden or self.is_stone:
            return False
        if self.is_wild:
            return True
        if not self.suit:
            return False
        if smeared:
            red = {"H", "D"}
            black = {"C", "S"}
            if target_suit in red:
                return self.suit in red
            if target_suit in black:
                return self.suit in black
        return self.suit == target_suit

    def short_label(self) -> str:
        if self.hidden:
            return f"[{self.index}:??(hidden)]"
        if self.is_stone:
            mods = self._mod_tags()
            return f"[{self.index}:Stone{mods}]"
        if self.rank and self.suit:
            sym = SUIT_SYMBOLS.get(self.suit, self.suit)
            mods = self._mod_tags()
            deb = "!" if self.debuff else ""
            return f"[{self.index}:{self.rank}{sym}{mods}{deb}]"
        return f"[{self.index}:{self.name or self.key}]"

    def _mod_tags(self) -> str:
        tags: list[str] = []
        if self.enhancement and self.enhancement != "m_stone":
            tags.append(self.enhancement.replace("m_", ""))
        if self.edition:
            tags.append(self.edition)
        if self.seal:
            tags.append(f"{self.seal}Seal")
        return f"({'/'.join(tags)})" if tags else ""


class CardAreaModel(BaseModel):
    count: int = 0
    limit: int = 0
    highlighted_limit: int = 5
    sort_mode: str | None = None
    includes_hidden_hand_cards: int = 0
    cards: list[CardModel] = Field(default_factory=list)


class PokerHandStats(BaseModel):
    visible: bool = True
    level: int = 1
    chips: float = 10
    mult: float = 1
    l_chips: float = 10
    l_mult: float = 1
    played: int = 0
    played_this_round: int = 0


class ActiveBlindModel(BaseModel):
    key: str = ""
    name: str = ""
    internal_name: str = ""
    chips_target: float = 300
    mult: float = 1.0
    boss: bool = False
    disabled: bool = False
    triggered: bool = False
    effect_text: str = ""


class ActiveTagModel(BaseModel):
    key: str = ""
    name: str = ""
    orbital_hand: str | None = None


class RunInfoModel(BaseModel):
    ante: int = 1
    round: int = 1
    dollars: int = 0
    bankrupt_at: int = 0
    interest_cap: int = 25
    interest_amount: int = 1
    inflation: int = 0
    discount_percent: int = 0
    deck_key: str = ""
    deck_name: str = ""
    stake: int = 1
    won: bool = False
    hands_played_total: int = 0
    unused_discards: int = 0
    skips: int = 0
    probabilities_normal: float = 1.0
    starting_deck_size: int = 52
    last_tarot_planet_key: str | None = None
    last_tarot_planet_name: str | None = None
    used_vouchers: list[str] = Field(default_factory=list)
    active_tags: list[ActiveTagModel] = Field(default_factory=list)
    consumeable_usage_total: dict[str, int] = Field(default_factory=dict)


class CurrentRoundModel(BaseModel):
    hands_left: int = 4
    hands_played: int = 0
    discards_left: int = 3
    discards_used: int = 0
    chips_scored: float = 0
    reroll_cost: int = 5
    free_rerolls: int = 0
    only_hand: str | bool | None = None
    most_played_poker_hand: str | None = None
    ancient_suit: str | None = None
    castle_suit: str | None = None
    idol_card: dict[str, Any] | None = None
    mail_rank: str | None = None


class ShopModel(BaseModel):
    jokers: CardAreaModel = Field(default_factory=CardAreaModel)
    vouchers: CardAreaModel = Field(default_factory=CardAreaModel)
    boosters: CardAreaModel = Field(default_factory=CardAreaModel)


class PackModel(BaseModel):
    choices_remaining: int = 0
    count: int = 0
    cards: list[CardModel] = Field(default_factory=list)


class BlindsContainerModel(BaseModel):
    active: ActiveBlindModel | None = None
    choices: dict[str, dict[str, Any]] = Field(default_factory=dict)
    blind_on_deck: str | None = None
    boss_rerolled: bool = False
    can_reroll_boss: bool = False


class SpecialDeckCardModel(BaseModel):
    rank: str = "?"
    suit: str = ""
    rank_id: int = 0
    enhancement: str | None = None
    edition: str | None = None
    seal: str | None = None

    def short_label(self) -> str:
        sym = SUIT_SYMBOLS.get(self.suit, self.suit)
        tags: list[str] = []
        if self.enhancement and self.enhancement != "m_stone":
            tags.append(self.enhancement.replace("m_", ""))
        if self.edition:
            tags.append(self.edition)
        if self.seal:
            tags.append(f"{self.seal}Seal")
        mod_str = f"({'/'.join(tags)})" if tags else ""
        return f"Stone{mod_str}" if self.rank == "Stone" else f"{self.rank}{sym}{mod_str}"


class FullDeckSummaryModel(BaseModel):
    total_cards: int = 0
    suit_counts: dict[str, int] = Field(default_factory=dict)
    rank_counts: dict[str, int] = Field(default_factory=dict)
    enhancement_counts: dict[str, int] = Field(default_factory=dict)
    seal_counts: dict[str, int] = Field(default_factory=dict)
    edition_counts: dict[str, int] = Field(default_factory=dict)
    special_cards: list[SpecialDeckCardModel] = Field(default_factory=list)


class GameStateModel(BaseModel):
    bridge_schema_version: int | None = None
    fps: int | None = None
    phase: str = "UNKNOWN"
    stage: str = "OTHER"
    is_pack_phase: bool = False
    win_screen_active: bool = False
    overlay_active: bool = False
    ready_for_input: bool = False
    run: RunInfoModel = Field(default_factory=RunInfoModel)
    current_round: CurrentRoundModel = Field(default_factory=CurrentRoundModel)
    poker_hands: dict[str, PokerHandStats] = Field(default_factory=dict)
    blinds: BlindsContainerModel = Field(default_factory=BlindsContainerModel)
    hand: CardAreaModel = Field(default_factory=CardAreaModel)
    jokers: CardAreaModel = Field(default_factory=CardAreaModel)
    consumables: CardAreaModel = Field(default_factory=CardAreaModel)
    deck_remaining: CardAreaModel = Field(default_factory=CardAreaModel)
    discard_count: int = 0
    playing_cards_total: int = 52
    full_deck_summary: FullDeckSummaryModel | None = None
    shop: ShopModel | None = None
    pack: PackModel | None = None

    def has_joker(self, key: str) -> bool:
        return any((not j.debuff and not j.hidden and j.key == key) for j in self.jokers.cards)
