import frappe
from frappe import _
from frappe.utils import today, add_days
from frappe.model.naming import make_autoname

from erpnext.projects.doctype.task.task import Task as ERPNextTask
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_mode_of_payment_info
from erpnext.accounts.party import get_party_account
from frappe.email.doctype.notification.notification import get_context

from one_compliance.one_compliance.utils import (
	create_project_completion_todos,
	send_notification,
	send_notification_to_roles,
)


class CustomTask(ERPNextTask):
	"""
	Custom Task extending ERPNext Task
	All compliance-specific business logic merged here.
	"""

	# -------------------------
	# Naming
	# -------------------------
	def autoname(self):
		if self.is_template:
			series = frappe.db.get_single_value("Compliance Settings", "task_template_series")
			if series:
				self.name = make_autoname(series + ".#####")
			else:
				frappe.throw(_("Please set the Task Template Series in Compliance Settings"))
		else:
			pass

	# -------------------------
	# Validation
	# -------------------------
	def validate(self):
		super().validate()
		self.append_users_to_project()
		if getattr(self, "hold", None) == 1:
			self.status = "Hold"

	def validate_status(self):
		super().validate_status()
		if self.project and self.exp_end_date:
			frappe.db.set_value("Project", self.project, "expected_end_date", self.exp_end_date)

	# -------------------------
	# On Update
	# -------------------------
	def on_update(self):
		super().on_update()
		self.set_task_time_line()
		self.task_on_update()
		self.subtask_on_update()
		self.make_sales_invoice()
		self.on_task_update()

	# -------------------------
	# After Insert
	# -------------------------
	def after_insert(self):
		self.set_task_readiness_flow_on_creation()

	# =========================================================
	# Business logic
	# =========================================================
	def append_users_to_project(self):
		if self.assigned_to and self.project and frappe.db.exists("Employee Group", self.assigned_to):
			employee_group = frappe.get_cached_doc("Employee Group", self.assigned_to)
			project_doc = frappe.get_doc("Project", self.project)
			existing_users = {u.user for u in project_doc.users}

			for employee in employee_group.employee_list:
				if employee.user_id and employee.user_id not in existing_users:
					project_doc.append("users", {"user": employee.user_id})

			if project_doc.is_dirty():
				project_doc.save(ignore_permissions=True)

	def set_task_time_line(self):
		if self.duration and self.exp_start_date:
			self.db_set("exp_end_date", add_days(self.exp_start_date, self.duration), update_modified=False)

	def subtask_on_update(self):
		if self.status == "Completed":
			incomplete = frappe.db.exists(
				"Task Document Item", {"parent": self.name, "is_completed": 0}
			)
			if incomplete:
				frappe.throw(_("Please complete all documents before marking the task as complete"))

	def task_on_update(self):
		if self.status != "Completed":
			return

		# Notify director
		if frappe.db.get_single_value(
			"Compliance Settings", "enable_task_complete_notification_for_director"
		):
			self.task_complete_notification_for_director()

		# Payable handling
		if getattr(self, "custom_is_payable", None):
			self.create_journal_entry()

		# Project completion logic
		if self.project and frappe.db.exists("Project", self.project):
			project = frappe.get_doc("Project", self.project)
			if project.status == "Completed":
				if project.sales_order and not frappe.db.get_value(
					"Sales Order", project.sales_order, "custom_is_rework"
				):
					create_project_completion_todos(project.sales_order, project.name)

		# Dependency check
		dependent_tasks = frappe.get_all("Task Depends On", filters={"task": self.name}, pluck="parent")
		if dependent_tasks:
			for dep_task_name in dependent_tasks:
				task = frappe.get_doc("Task", dep_task_name)
				if all(frappe.db.get_value("Task", dep.task, "status") == "Completed" for dep in task.depends_on):
					if task.status != "Completed":
						task.db_set("status", "Completed")

	def task_complete_notification_for_director(self):
		context = get_context(self)
		send_notification_to_roles(
			self, "Director", context, "task_complete_notification_for_director"
		)

	def create_journal_entry(self):
		if self.custom_payable_amount and self.custom_mode_of_payment:
			account = get_party_account("Customer", self.customer, self.company)
			payment_account = get_mode_of_payment_info(self.custom_mode_of_payment, self.company)
			default_account = payment_account[0]["default_account"]

			journal_entry = frappe.new_doc("Journal Entry")
			journal_entry.update(
				{
					"voucher_type": "Bank Entry",
					"cheque_no": self.custom_reference_number,
					"cheque_date": self.custom_reference_date,
					"user_remark": self.custom_user_remark,
					"posting_date": today(),
				}
			)
			journal_entry.append(
				"accounts",
				{
					"account": account,
					"party_type": "Customer",
					"party": self.customer,
					"project": self.project,
					"debit_in_account_currency": self.custom_payable_amount,
				},
			)
			journal_entry.append(
				"accounts",
				{
					"account": default_account,
					"project": self.project,
					"credit_in_account_currency": self.custom_payable_amount,
				},
			)
			journal_entry.insert(ignore_permissions=True)
			frappe.msgprint("Journal Entry is created Successfully", alert=True)

	def make_sales_invoice(self):
		if self.status != "Completed" or not self.project or not frappe.db.exists("Project", self.project):
			return

		project = frappe.get_doc("Project", self.project)
		if project.status != "Completed" or not project.compliance_sub_category:
			return

		if frappe.db.exists("Compliance Sub Category", project.compliance_sub_category):
			sub_category_doc = frappe.get_cached_doc(
				"Compliance Sub Category", project.compliance_sub_category
			)
			if sub_category_doc.is_billable:
				sales_order = (
					project.sales_order
					or frappe.db.get_value("Sales Order", {"project": project.name}, "name")
				)

				if sales_order:
					project.db_set("sales_order", sales_order, update_modified=False)
					sales_order_status, is_rework = frappe.db.get_value(
						"Sales Order", sales_order, ["workflow_state", "custom_is_rework"]
					)

					if sales_order_status == "In Progress":
						new_state = "Completed" if is_rework else "Proforma Invoice"
						frappe.db.set_value("Sales Order", sales_order, "workflow_state", new_state)
					elif sales_order_status == "Pre-Invoice":
						frappe.db.set_value("Sales Order", sales_order, "workflow_state", "Invoiced")
				else:
					payment_terms, rate = None, None
					if project.compliance_agreement and frappe.db.exists("Compliance Agreement", project.compliance_agreement):
						payment_terms, rate = frappe.db.get_value(
							"Compliance Agreement",
							project.compliance_agreement,
							["default_payment_terms_template", None],
						)
						rate = self.get_rate_from_compliance_agreement(
							project.compliance_agreement, project.compliance_sub_category
						) or sub_category_doc.rate
					else:
						rate = sub_category_doc.rate
					self.create_sales_order(project, rate, sub_category_doc, payment_terms)

	def create_sales_invoice(self, project, payment_terms, rate, sub_category_doc):
		si = frappe.new_doc("Sales Invoice")
		si.update(
			{
				"customer": project.customer,
				"posting_date": today(),
				"project": project.name,
				"company": project.company,
			}
		)
		if payment_terms:
			si.default_payment_terms_template = payment_terms

		income_account = (
			self.get_company_income_account(project.company, sub_category_doc.name)
			or frappe.db.get_value("Company", project.company, "default_income_account")
		)

		si.append(
			"items",
			{
				"item_code": sub_category_doc.item_code,
				"item_name": sub_category_doc.sub_category,
				"rate": rate,
				"qty": 1,
				"income_account": income_account,
				"description": project.custom_project_service,
			},
		)
		si.save(ignore_permissions=True)

	def create_sales_order(self, project, rate, sub_category_doc, payment_terms=None, submit=False):
		so = frappe.new_doc("Sales Order")
		so.update(
			{
				"customer": project.customer,
				"posting_date": today(),
				"delivery_date": today(),
				"project": project.name,
				"company": project.company,
			}
		)
		if payment_terms:
			so.payment_terms_template = payment_terms
		so.append(
			"items",
			{
				"item_code": sub_category_doc.item_code,
				"item_name": sub_category_doc.sub_category,
				"rate": rate,
				"qty": 1,
				"description": project.custom_project_service,
			},
		)
		so.insert(ignore_permissions=True, ignore_mandatory=True)
		so.submit()
		frappe.db.set_value("Project", project.name, "sales_order", so.name, update_modified=False)
		frappe.msgprint(f"Sales Order {so.name} Created against {project.name}", alert=True)

	def set_task_readiness_flow_on_creation(self):
		if not self.compliance_sub_category:
			return
		compliance_subcategory = frappe.get_cached_doc("Compliance Sub Category", self.compliance_sub_category)
		if not compliance_subcategory.project_template:
			return

		project_template = frappe.get_cached_doc("Project Template", compliance_subcategory.project_template)
		if not project_template.enable_task_readiness_flow:
			return

		template_task_subjects = [task.subject for task in project_template.tasks]
		if not template_task_subjects:
			return

		# Only first subject becomes "Ready"
		if self.subject == template_task_subjects[0]:
			earliest_task = frappe.db.get_value(
				"Task",
				{"project": self.project, "subject": self.subject},
				"name",
				order_by="creation asc",
			)
			status = "Ready" if earliest_task == self.name else "Not Ready"
		else:
			status = "Not Ready"
		frappe.db.set_value("Task", self.name, "readiness_status", status, update_modified=False)

	def on_task_update(self):
		if self.status != "Completed" or self.readiness_status != "Ready":
			return

		project = frappe.get_doc("Project", self.project)
		if not project.compliance_sub_category:
			return

		compliance_subcategory = frappe.get_cached_doc("Compliance Sub Category", project.compliance_sub_category)
		if not compliance_subcategory.project_template:
			return

		template_task_subjects = [task.subject for task in frappe.get_cached_doc("Project Template", compliance_subcategory.project_template).tasks]

		try:
			current_index = template_task_subjects.index(self.subject)
			if current_index + 1 < len(template_task_subjects):
				next_subject = template_task_subjects[current_index + 1]
				next_task = frappe.db.get_value(
					"Task",
					{
						"project": self.project,
						"subject": next_subject,
						"readiness_status": ["!=", "Ready"],
						"status": ["not in", ["Completed", "Cancelled"]],
					},
					"name",
					order_by="creation asc",
				)
				if next_task:
					frappe.db.set_value("Task", next_task, "readiness_status", "Ready", update_modified=False)
		except ValueError:
			pass

	# -------------------------
	# Helpers
	# -------------------------
	def get_rate_from_compliance_agreement(self, compliance_agreement, compliance_sub_category):
		return frappe.db.get_value(
			"Compliance Category Details",
			{"parent": compliance_agreement, "compliance_sub_category": compliance_sub_category},
			"rate",
		)

	def get_company_income_account(self, company, compliance_sub_category):
		return frappe.db.get_value(
			"Sub Category Account",
			{"parent": compliance_sub_category, "company": company},
			"default_income_account",
		)

	def update_expected_dates_in_task(self):
		if not self.expected_start_date and self.start_date:
			self.expected_start_date = self.start_date
		if not self.expected_end_date and self.end_date:
			self.expected_end_date = self.end_date
		self.save(ignore_permissions=True)

@frappe.whitelist()
def check_readiness_edit_permission(user):
    # Get the role allowed to change readiness status from Compliance Settings
    allowed_role = frappe.db.get_single_value("Compliance Settings", "role_allowed_to_change_readiness_status")

    # Check if the given user has this role
    has_role = frappe.db.exists("Has Role", {"parent": user, "role": allowed_role})

    return True if has_role else False

def get_permission_query_conditions(user):
	if not user:
		user = frappe.session.user
	return f"(owner = '{user}' or _assign like '%{user}%')"