"""Shared dependency checks after module responsibility cleanup."""

from localization import (
    api,
    assembly,
    assembly_constraints,
    file_context,
    public_test_analysis,
    public_test_plan,
    source_extract,
)


def test_features_share_file_context():
    for module in (api, assembly, source_extract, public_test_plan):
        assert module.check_snapshot is file_context.check_snapshot
    assert source_extract.create_snapshot is public_test_analysis.create_snapshot is file_context.create_snapshot
    assert assembly.SourceText is file_context.SourceText
    assert assembly_constraints.prompt_files is public_test_plan.prompt_files is file_context.prompt_files
    assert not hasattr(public_test_analysis, "UpstreamTests")


def test_code_text_preserves_rust_lifetimes_and_cpp_digit_separators():
    rust = "pub fn pick<'a>(x: &'a str) -> &'a str { x }\nuse std::collections::HashMap;\n"
    masked_rust = file_context.code_text(rust, "Rust")
    assert "HashMap" in masked_rust and "fn pick" in masked_rust

    cpp = "long big = 1'000'000;\nint next_fn() { return 42; }\n"
    masked_cpp = file_context.code_text(cpp, "C++")
    assert "next_fn" in masked_cpp and "return 42" in masked_cpp
