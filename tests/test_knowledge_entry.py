from rivulet.entry import main


def test_knowledge_entry_uses_selected_workspace(tmp_path, capsys):
    args = ["knowledge", "--workspace", str(tmp_path)]
    assert main(args + ["put", "memory", "preference", "--content", "Use metric units",
                        "--use-in-context"]) == 0
    capsys.readouterr()
    assert main(args + ["search", "metric"]) == 0
    assert "Use metric units" in capsys.readouterr().out
    assert main(args + ["delete", "memory", "preference"]) == 0
