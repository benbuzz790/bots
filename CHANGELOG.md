# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

- Moved the piano synthesizer and the `@lazy` decorators out to separate repositories; `@lazy` now lives in `lazy-impl` (#264).
- Refactored `meta_tools`: simpler `message_bot`, and `initialize_file_bot` takes a model choice (#267).
- Rewrote the README and the primers as narrative prose (#269).
- Added `bots/foundation/models.py` as the single source of truth for models, with "latest" aliases resolved from the Anthropic models API; `model_registry` is now a view built from it, plus the `update_model_registry` script and the `validate_models_hook` pre-commit hook (#270).

## [3.0.0] - 2025-10-03

### Major Release - 248 commits since v2.0.0

This is a significant release representing months of development, testing, and refinement.

### Highlights

- **Multi-Provider Support**: Full support for Anthropic Claude, OpenAI GPT, and Google Gemini
- **Enhanced Testing**: Comprehensive test suite with 97%+ pass rate across all providers
- **CLI Improvements**: Updated CLI with latest models and improved functional prompts
- **Tool Ecosystem**: Expanded tool library including web search, python_edit, and self-tools
- **CI/CD Stability**: Fixed encoding issues, improved workflow reliability

### Added (25+ new features)

- Google Gemini API integration
- MockBot testing infrastructure
- Web search tool with structured output
- Enhanced python_edit tool with comprehensive documentation
- Branch_self tool for parallel conversation exploration
- Functional prompts system (par_branch, par_branch_while, etc.)
- Tutorial and getting started guides

### Fixed (71+ bug fixes)

- CI/CD pipeline encoding (BOM) issues
- Test reliability across all providers
- Tool execution and result integration
- Function calling formats for all APIs
- Save/load functionality for all bot types
- Infinite loop prevention in tool calls
- CLI parameter handling and error messages

### Improved (24+ updates)

- Test coverage and stability
- Error handling and reporting
- Code formatting (Black 25.9.0)
- Documentation and guides
- Model support (Claude 4.5 Sonnet, GPT-4, Gemini 2.5)

### Technical Details

- 248 commits since v2.0.0
- Upgraded to Black 25.9.0 for code formatting
- Fixed actionlint workflow configuration
- Added comprehensive test matrix for all providers
- Improved tool serialization and deserialization

## [2.0.0] - Previous Release

Initial tagged release.
