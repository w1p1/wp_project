"""确定性规则函数单元测试（分级、危急值、随访）。"""
from app.capabilities.tools.followup import followup_rule
from app.capabilities.tools.metric import check_critical, classify_bp, classify_glucose, validate_bp


def test_bp_levels():
    assert "正常血压" in classify_bp(115, 75)["grade"]
    assert classify_bp(130, 85)["grade"] == "正常高值"
    assert classify_bp(155, 95)["grade"] == "1级高血压"
    assert classify_bp(145, 85)["grade"] == "1级高血压（单纯收缩期高血压）"
    assert classify_bp(165, 105)["grade"] == "2级高血压"
    assert classify_bp(185, 115)["grade"] == "3级高血压"
    assert classify_bp(155, 95)["hit_range"] == "140~159 和/或 90~99"


def test_bp_validation():
    assert validate_bp(155, 95)[0] is True
    assert validate_bp(90, 120)[0] is False
    assert validate_bp(400, 90)[0] is False


def test_glucose_levels():
    assert classify_glucose(3.5)["grade"] == "低血糖"
    assert classify_glucose(5.5)["grade"] == "空腹血糖正常"
    assert classify_glucose(6.8)["grade"] == "空腹血糖受损（糖尿病前期）"
    assert classify_glucose(7.8)["grade"] == "达到糖尿病诊断切点（需复测确认）"
    assert classify_glucose(9.5, "postprandial")["grade"] == "糖耐量减低（糖尿病前期）"
    assert classify_glucose(12.0, "postprandial")["grade"] == "达到糖尿病诊断切点（需复测确认）"


def test_critical_and_followup():
    assert check_critical("bp", 185, 115)["critical"] is True
    assert check_critical("bp", 155, 95)["critical"] is False
    assert check_critical("fasting_glucose", value=3.5)["critical"] is True
    assert "2周" in followup_rule(False)["frequency"]
    assert "连续2次" in followup_rule(False, consecutive_uncontrolled=2)["referral_tip"]
    assert "3个月" in followup_rule(True)["frequency"]
