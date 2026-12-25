from app.core.permissions import validate_roles
from app.services.agent_service import build_system_prompt


def test_admin_prompt_has_no_booking_tools_and_refuses():
    prompt = build_system_prompt(validate_roles(["admin"]))

    assert "create_lab_reservation" not in prompt
    assert "create_equipment_reservation" not in prompt
    assert "search_lab_docs" in prompt
    assert "当前账号没有预约权限" in prompt
    assert "约明天实验室" in prompt
    assert "日期与预约流程" not in prompt


def test_student_prompt_only_allows_equipment():
    prompt = build_system_prompt(validate_roles(["student"]))

    assert "create_equipment_reservation" in prompt
    assert "create_lab_reservation" not in prompt
    assert "不能预约：实验室" in prompt
    assert "当前账号没有预约权限" not in prompt
    assert "不具备任何预约创建工具" not in prompt


def test_teacher_prompt_allows_both_booking_types():
    prompt = build_system_prompt(validate_roles(["teacher"]))

    assert "create_lab_reservation" in prompt
    assert "create_equipment_reservation" in prompt
    assert "当前账号可以预约：实验室、设备" in prompt
    assert "当前账号没有预约权限" not in prompt
    assert "不具备任何预约创建工具" not in prompt


def test_teacher_admin_prompt_allows_both():
    prompt = build_system_prompt(validate_roles(["teacher", "admin"]))

    assert "create_lab_reservation" in prompt
    assert "create_equipment_reservation" in prompt
    assert "当前账号没有预约权限" not in prompt
    assert "不具备任何预约创建工具" not in prompt
