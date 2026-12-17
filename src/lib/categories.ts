import categoryDefinitions from "../../data/categories.json";
import type { MealCategoryId } from "@/types";

export type MealCategory = {
  id: MealCategoryId;
  label: string;
};

export const MEAL_CATEGORIES = categoryDefinitions as MealCategory[];

export const MEAL_CATEGORY_IDS: MealCategoryId[] = MEAL_CATEGORIES.map(
  (category) => category.id,
);

export const MEAL_CATEGORY_LABELS: Record<MealCategoryId, string> =
  Object.fromEntries(
    MEAL_CATEGORIES.map((category) => [category.id, category.label]),
  ) as Record<MealCategoryId, string>;

export function isMealCategoryId(value: string): value is MealCategoryId {
  return MEAL_CATEGORY_IDS.includes(value as MealCategoryId);
}

export function getCategoryLabel(id: string): string {
  return isMealCategoryId(id) ? MEAL_CATEGORY_LABELS[id] : id;
}
