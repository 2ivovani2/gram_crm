/** Preserve HTML constraints while the application owns validation feedback. */
export function adminFormError(form: HTMLFormElement): string {
  const fields = form.querySelectorAll<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>("input,select,textarea");
  for (const field of fields) {
    const invalid = field.willValidate && !field.validity.valid;
    field.setAttribute("aria-invalid", String(invalid));
    if (!invalid) continue;
    field.focus();
    const label = field.labels?.[0]?.firstChild?.textContent?.trim() || field.name || "Значение";
    if (field.validity.valueMissing) return `Заполните поле «${label}».`;
    if (field instanceof HTMLInputElement && (field.validity.rangeUnderflow || field.validity.rangeOverflow)) return `Проверьте поле «${label}»: допустимо от ${field.min || "минимума"} до ${field.max || "максимума"}.`;
    if (field.validity.tooLong || field.validity.tooShort) return `Проверьте длину поля «${label}».`;
    return `Проверьте формат поля «${label}».`;
  }
  return "";
}
