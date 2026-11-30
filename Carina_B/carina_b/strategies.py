"""Names shared by repair prompts, iteration records and terminal output."""

PROOF_CONFIG = 'PS1'
SPEC_CORRECTION = 'PS2'
PROOF_COMPLETION = 'PS3'
OTHER = 'PS4'
CHEAT_REPAIR = 'EX1'

STRATEGIES = {
    PROOF_CONFIG: '证明配置',
    SPEC_CORRECTION: '语法修正',
    PROOF_COMPLETION: '证明补全',
    OTHER: '其他',
    CHEAT_REPAIR: '作弊修复',
}

# Old evidence remains readable in place; new records always use current codes.
_LEGACY = {'S1': PROOF_CONFIG, 'S2': SPEC_CORRECTION,
           'S3': CHEAT_REPAIR, 'S4': PROOF_COMPLETION}


def strategy_code(value):
    return _LEGACY.get(value, value)


def strategy_name(value):
    return STRATEGIES[strategy_code(value)]
