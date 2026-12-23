import MiniSearch from "minisearch";

import type { MealCategoryId, Resepi } from "@/types";
import {
  getCategoryLabel,
  isMealCategoryId,
  MEAL_CATEGORY_IDS,
} from "@/lib/categories";

export type SearchDocument = {
  id: string;
  title: string;
  caption: string;
  ingredients: string;
  categories: string;
};

export const SEARCH_BOOST = {
  title: 4,
  ingredients: 2,
  categories: 2,
  caption: 1,
};

const SEARCH_OPTIONS = {
  boost: SEARCH_BOOST,
  prefix: true,
  fuzzy: 0.2,
  combineWith: "AND" as const,
};

function toSearchDocument(recipe: Resepi): SearchDocument {
  return {
    id: recipe.id,
    title: recipe.title,
    caption: recipe.caption,
    ingredients: recipe.ingredients.join(" "),
    categories: recipe.categories
      .map((category) => `${category} ${getCategoryLabel(category)}`)
      .join(" "),
  };
}

export function createSearchIndex(recipes: Resepi[]) {
  const index = new MiniSearch<SearchDocument>({
    idField: "id",
    fields: ["title", "ingredients", "categories", "caption"],
    storeFields: ["id"],
  });

  index.addAll(recipes.map(toSearchDocument));
  return index;
}

export function getAvailableCategoryIds(recipes: Resepi[]): MealCategoryId[] {
  const present = new Set<string>();

  for (const recipe of recipes) {
    for (const category of recipe.categories) {
      if (isMealCategoryId(category)) present.add(category);
    }
  }

  return MEAL_CATEGORY_IDS.filter((id) => present.has(id));
}

export function hasSelectedCategory(
  recipe: Resepi,
  selected: Set<string>,
): boolean {
  return recipe.categories.some((category) => selected.has(category));
}

export function filterByCategories(
  recipes: Resepi[],
  selectedCategories: MealCategoryId[],
): Resepi[] {
  if (selectedCategories.length === 0) return recipes;

  const selected = new Set<string>(selectedCategories);
  return recipes.filter((recipe) => hasSelectedCategory(recipe, selected));
}

export function searchRecipes(
  index: ReturnType<typeof createSearchIndex>,
  recipes: Resepi[],
  options: { query: string; categories: MealCategoryId[] },
): Resepi[] {
  const query = options.query.trim();
  const selectedCategories =
    options.categories.length > 0 ? new Set(options.categories) : null;

  if (!query) {
    return filterByCategories(recipes, options.categories);
  }

  const byId = new Map(recipes.map((recipe) => [recipe.id, recipe]));
  const results = index.search(query, {
    ...SEARCH_OPTIONS,
    ...(selectedCategories
      ? {
          filter: (result) => {
            const recipe = byId.get(String(result.id));
            return Boolean(
              recipe && hasSelectedCategory(recipe, selectedCategories),
            );
          },
        }
      : {}),
  });

  return results
    .map((result) => byId.get(String(result.id)))
    .filter((recipe): recipe is Resepi => Boolean(recipe));
}

export function getCaptionSnippet(caption: string, maxLength = 120): string {
  const normalized = caption.replace(/\s+/g, " ").trim();

  if (normalized.length <= maxLength) return normalized;
  return `${normalized.slice(0, maxLength).trimEnd()}…`;
}
